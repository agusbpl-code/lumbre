// Persistent PDF render worker using MuPDF (optional, with poppler-cpp fallback) + libpng.
// Protocol (stdin -> stdout, one command per line):
//   PING
//     -> PONG\n
//   INFO
//     -> INFO backend=mupdf fallback=poppler\n   (when built with LUMBRE_HAVE_MUPDF)
//     -> INFO backend=poppler\n
//   RENDER <page_1based> <scale_to> <format: rgb|eink|eink4|eink8> <crop: 0|1> <path>
//     -> OK <byte_len>\n<byte_len raw PNG bytes>
//     -> ERR <message>\n

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <iostream>
#include <list>
#include <memory>
#include <sstream>
#include <string>
#include <sys/stat.h>
#include <unordered_map>
#include <vector>

#include <png.h>
#include <poppler/cpp/poppler-document.h>
#include <poppler/cpp/poppler-image.h>
#include <poppler/cpp/poppler-page-renderer.h>
#include <poppler/cpp/poppler-page.h>

#ifdef LUMBRE_HAVE_MUPDF
#include <mupdf/fitz.h>
#endif

namespace {

constexpr std::size_t kMaxOpenDocs = 4;
constexpr int kCropThreshold = 245;
constexpr int kCropPadding = 12;
constexpr int kMaxRenderedDim = 8192;
constexpr std::size_t kMaxLineLen = 65536;

struct CachedDoc {
    std::string path;
    ino_t ino = 0;
    time_t mtime_sec = 0;
    long mtime_nsec = 0;
    off_t size = 0;
    std::unique_ptr<poppler::document> doc;
};

class DocCache {
public:
    poppler::document *get(const std::string &path) {
        struct stat st {};
        if (::stat(path.c_str(), &st) != 0) {
            return nullptr;
        }
        auto it = index_.find(path);
        if (it != index_.end()) {
            if (it->second->ino == st.st_ino &&
                it->second->mtime_sec == st.st_mtim.tv_sec &&
                it->second->mtime_nsec == st.st_mtim.tv_nsec &&
                it->second->size == st.st_size) {
                items_.splice(items_.begin(), items_, it->second);
                return it->second->doc.get();
            }
            items_.erase(it->second);
            index_.erase(it);
        }
        std::unique_ptr<poppler::document> doc(poppler::document::load_from_file(path));
        if (!doc || doc->is_locked()) {
            return nullptr;
        }
        CachedDoc entry;
        entry.path = path;
        entry.ino = st.st_ino;
        entry.mtime_sec = st.st_mtim.tv_sec;
        entry.mtime_nsec = st.st_mtim.tv_nsec;
        entry.size = st.st_size;
        entry.doc = std::move(doc);
        items_.push_front(std::move(entry));
        index_[path] = items_.begin();
        while (items_.size() > kMaxOpenDocs) {
            auto last = items_.end();
            --last;
            index_.erase(last->path);
            items_.erase(last);
        }
        return items_.front().doc.get();
    }

private:
    std::list<CachedDoc> items_;
    std::unordered_map<std::string, std::list<CachedDoc>::iterator> index_;
};

void pngWriteVec(png_structp png_ptr, png_bytep data, png_size_t length) {
    auto *out = static_cast<std::vector<uint8_t> *>(png_get_io_ptr(png_ptr));
    out->insert(out->end(), data, data + length);
}

void pngFlushNoop(png_structp) {}

inline uint8_t toGray(uint8_t r, uint8_t g, uint8_t b) {
    // Integer BT.601 luminance approximation
    return static_cast<uint8_t>((77u * r + 150u * g + 29u * b) >> 8);
}

struct CropBox {
    int x0 = 0;
    int y0 = 0;
    int x1 = 0;
    int y1 = 0;
};

enum class PixelFormat {
    Bgra32,  // Little-endian BGRA (poppler::image::format_argb32)
    Rgb24,   // Packed 3-byte RGB (MuPDF RGB pixmap or poppler::image::format_rgb24)
    Gray8,   // 1-byte Gray (MuPDF Gray pixmap or poppler::image::format_gray8)
};

struct PixelView {
    const uint8_t *data = nullptr;
    int width = 0;
    int height = 0;
    std::ptrdiff_t bytesPerRow = 0;
    PixelFormat format = PixelFormat::Rgb24;
};

int pixelBytesForFormat(PixelFormat fmt) {
    switch (fmt) {
        case PixelFormat::Bgra32:
            return 4;
        case PixelFormat::Rgb24:
            return 3;
        case PixelFormat::Gray8:
            return 1;
    }
    return 0;
}

bool toPixelView(const poppler::image &img, PixelView &view) {
    PixelFormat fmt = PixelFormat::Bgra32;
    switch (img.format()) {
        case poppler::image::format_argb32:
            fmt = PixelFormat::Bgra32;
            break;
        case poppler::image::format_rgb24:
            fmt = PixelFormat::Rgb24;
            break;
        case poppler::image::format_gray8:
            fmt = PixelFormat::Gray8;
            break;
        default:
            return false;
    }
    view.data = reinterpret_cast<const uint8_t *>(img.const_data());
    view.width = img.width();
    view.height = img.height();
    view.bytesPerRow = static_cast<std::ptrdiff_t>(img.bytes_per_row());
    view.format = fmt;
    return true;
}

bool readBoundedLine(std::istream &in, std::string &line, std::size_t maxLen, bool &tooLong) {
    line.clear();
    tooLong = false;
    char ch = '\0';
    while (in.get(ch)) {
        if (ch == '\n') {
            return true;
        }
        if (line.size() < maxLen) {
            line.push_back(ch);
        } else {
            tooLong = true;
        }
    }
    return !line.empty() || tooLong;
}

CropBox detectCropBox(const PixelView &img) {
    const int w = img.width;
    const int h = img.height;
    CropBox full{0, 0, w, h};
    if (w < 64 || h < 64) {
        return full;
    }
    const std::ptrdiff_t bpr = img.bytesPerRow;
    const auto fmt = img.format;
    const int pxBytes = pixelBytesForFormat(fmt);
    const uint8_t *base = img.data;
    if (!base || pxBytes <= 0 || bpr <= 0 ||
        static_cast<std::size_t>(bpr) < static_cast<std::size_t>(w) * static_cast<std::size_t>(pxBytes)) {
        return full;
    }

    auto isInk = [&](int x, int y) -> bool {
        const uint8_t *row = base + static_cast<std::size_t>(y) * static_cast<std::size_t>(bpr);
        if (fmt == PixelFormat::Bgra32) {
            const uint8_t *px = row + static_cast<std::size_t>(x) * 4;
            uint8_t a = px[3];
            if (a < 16) return false;
            return toGray(px[2], px[1], px[0]) < kCropThreshold;
        }
        if (fmt == PixelFormat::Rgb24) {
            const uint8_t *px = row + static_cast<std::size_t>(x) * 3;
            return toGray(px[0], px[1], px[2]) < kCropThreshold;
        }
        if (fmt == PixelFormat::Gray8) {
            return row[x] < kCropThreshold;
        }
        return false;
    };

    int minX = w, minY = h, maxX = -1, maxY = -1;
    // Stride of 2 keeps detection super fast on large pages
    for (int y = 0; y < h; y += 2) {
        for (int x = 0; x < w; x += 2) {
            if (isInk(x, y)) {
                if (x < minX) minX = x;
                if (x > maxX) maxX = x;
                if (y < minY) minY = y;
                if (y > maxY) maxY = y;
            }
        }
    }
    if (maxX < minX || maxY < minY) {
        return full;
    }
    int x0 = std::max(0, minX - kCropPadding);
    int y0 = std::max(0, minY - kCropPadding);
    int x1 = std::min(w, maxX + 1 + kCropPadding);
    int y1 = std::min(h, maxY + 1 + kCropPadding);
    // Avoid over-cropping nearly blank pages
    if ((x1 - x0) < w * 3 / 10 || (y1 - y0) < h * 3 / 10) {
        return full;
    }
    return {x0, y0, x1, y1};
}

std::string formatCropText(const CropBox &box, int fullW, int fullH) {
    if (fullW <= 0 || fullH <= 0) {
        return {};
    }
    if (box.x0 <= 0 && box.y0 <= 0 && box.x1 >= fullW && box.y1 >= fullH) {
        return {};
    }
    const double cx = static_cast<double>(box.x0) / static_cast<double>(fullW);
    const double cy = static_cast<double>(box.y0) / static_cast<double>(fullH);
    const double cw = static_cast<double>(box.x1 - box.x0) / static_cast<double>(fullW);
    const double ch = static_cast<double>(box.y1 - box.y0) / static_cast<double>(fullH);
    char buf[128];
    std::snprintf(buf, sizeof(buf), "%.6f,%.6f,%.6f,%.6f", cx, cy, cw, ch);
    return std::string(buf);
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((noinline))
#endif
bool writePngRows(const uint8_t *base, std::ptrdiff_t bpr, PixelFormat fmt, const CropBox &box,
                  int outW, int outH, bool isEink4, bool isEink8, std::vector<uint8_t> &out,
                  uint8_t *rowBuf, std::size_t rowBytes, char *cropTextMut) {
    png_structp png_ptr = png_create_write_struct(PNG_LIBPNG_VER_STRING, nullptr, nullptr, nullptr);
    if (!png_ptr) return false;
    png_infop info_ptr = png_create_info_struct(png_ptr);
    if (!info_ptr) {
        png_destroy_write_struct(&png_ptr, nullptr);
        return false;
    }
    if (setjmp(png_jmpbuf(png_ptr))) {
        png_destroy_write_struct(&png_ptr, &info_ptr);
        return false;
    }

    png_set_write_fn(png_ptr, &out, pngWriteVec, pngFlushNoop);
    png_set_compression_level(png_ptr, 3);
    png_set_filter(png_ptr, 0, PNG_FILTER_SUB);

    int color_type = PNG_COLOR_TYPE_RGB;
    int bit_depth = 8;
    if (isEink4) {
        color_type = PNG_COLOR_TYPE_GRAY;
        bit_depth = 4;
    } else if (isEink8) {
        color_type = PNG_COLOR_TYPE_GRAY;
        bit_depth = 8;
    }
    png_set_IHDR(png_ptr, info_ptr, static_cast<png_uint_32>(outW), static_cast<png_uint_32>(outH),
                 bit_depth, color_type, PNG_INTERLACE_NONE, PNG_COMPRESSION_TYPE_DEFAULT,
                 PNG_FILTER_TYPE_DEFAULT);
    if (cropTextMut && cropTextMut[0] != '\0') {
        static const char kCropKey[] = "lumbre:crop";
        char keyBuf[sizeof(kCropKey)];
        std::memcpy(keyBuf, kCropKey, sizeof(kCropKey));
        png_text textChunk{};
        textChunk.compression = PNG_TEXT_COMPRESSION_NONE;
        textChunk.key = keyBuf;
        textChunk.text = cropTextMut;
        textChunk.text_length = std::strlen(cropTextMut);
        png_set_text(png_ptr, info_ptr, &textChunk, 1);
    }
    png_write_info(png_ptr, info_ptr);

    for (int y = 0; y < outH; ++y) {
        const uint8_t *srcRow =
            base + static_cast<std::size_t>(box.y0 + y) * static_cast<std::size_t>(bpr);
        if (isEink4) {
            std::fill_n(rowBuf, rowBytes, static_cast<uint8_t>(0));
            for (int x = 0; x < outW; ++x) {
                uint8_t g = 255;
                if (fmt == PixelFormat::Bgra32) {
                    const uint8_t *px = srcRow + static_cast<std::size_t>(box.x0 + x) * 4;
                    g = (px[3] < 16) ? 255 : toGray(px[2], px[1], px[0]);
                } else if (fmt == PixelFormat::Rgb24) {
                    const uint8_t *px = srcRow + static_cast<std::size_t>(box.x0 + x) * 3;
                    g = toGray(px[0], px[1], px[2]);
                } else if (fmt == PixelFormat::Gray8) {
                    g = srcRow[box.x0 + x];
                }
                uint8_t q4 = static_cast<uint8_t>((g + 8) / 17);
                if (q4 > 15) q4 = 15;
                if ((x & 1) == 0) {
                    rowBuf[x >> 1] |= static_cast<uint8_t>(q4 << 4);
                } else {
                    rowBuf[x >> 1] |= q4;
                }
            }
        } else if (isEink8) {
            for (int x = 0; x < outW; ++x) {
                uint8_t g = 255;
                if (fmt == PixelFormat::Bgra32) {
                    const uint8_t *px = srcRow + static_cast<std::size_t>(box.x0 + x) * 4;
                    g = (px[3] < 16) ? 255 : toGray(px[2], px[1], px[0]);
                } else if (fmt == PixelFormat::Rgb24) {
                    const uint8_t *px = srcRow + static_cast<std::size_t>(box.x0 + x) * 3;
                    g = toGray(px[0], px[1], px[2]);
                } else if (fmt == PixelFormat::Gray8) {
                    g = srcRow[box.x0 + x];
                }
                rowBuf[x] = g;
            }
        } else {
            for (int x = 0; x < outW; ++x) {
                uint8_t r = 255, g = 255, b = 255;
                if (fmt == PixelFormat::Bgra32) {
                    const uint8_t *px = srcRow + static_cast<std::size_t>(box.x0 + x) * 4;
                    if (px[3] >= 16) {
                        r = px[2];
                        g = px[1];
                        b = px[0];
                    }
                } else if (fmt == PixelFormat::Rgb24) {
                    const uint8_t *px = srcRow + static_cast<std::size_t>(box.x0 + x) * 3;
                    r = px[0];
                    g = px[1];
                    b = px[2];
                } else if (fmt == PixelFormat::Gray8) {
                    r = g = b = srcRow[box.x0 + x];
                }
                rowBuf[x * 3 + 0] = r;
                rowBuf[x * 3 + 1] = g;
                rowBuf[x * 3 + 2] = b;
            }
        }
        png_write_row(png_ptr, rowBuf);
    }

    png_write_end(png_ptr, info_ptr);
    png_destroy_write_struct(&png_ptr, &info_ptr);
    return true;
}

bool encodePng(const PixelView &img, const CropBox &box, const std::string &mode,
               std::vector<uint8_t> &out, const std::string &cropText = std::string()) {
    const int imgW = img.width;
    const int imgH = img.height;
    if (imgW <= 0 || imgH <= 0) {
        return false;
    }
    if (box.x0 < 0 || box.y0 < 0 || box.x1 > imgW || box.y1 > imgH) {
        return false;
    }
    const int outW = box.x1 - box.x0;
    const int outH = box.y1 - box.y0;
    if (outW <= 0 || outH <= 0) {
        return false;
    }

    const std::ptrdiff_t bpr = img.bytesPerRow;
    const auto fmt = img.format;
    const int pxBytes = pixelBytesForFormat(fmt);
    const uint8_t *base = img.data;
    if (!base || pxBytes <= 0 || bpr <= 0 ||
        static_cast<std::size_t>(bpr) < static_cast<std::size_t>(imgW) * static_cast<std::size_t>(pxBytes)) {
        return false;
    }

    const bool isEink4 = (mode == "eink" || mode == "eink4");
    const bool isEink8 = (mode == "eink8");
    if (!isEink4 && !isEink8 && mode != "rgb") {
        return false;
    }

    const std::size_t rowBytes = isEink4 ? static_cast<std::size_t>((outW + 1) / 2)
                                         : static_cast<std::size_t>(outW) * (isEink8 ? 1 : 3);
    // Keep C++ objects with non-trivial destructors outside the setjmp frame so
    // longjmp on libpng errors never bypasses destructors or triggers -Wclobbered.
    std::vector<uint8_t> rowBuf(rowBytes);
    out.clear();
    out.reserve(static_cast<std::size_t>(outW) * static_cast<std::size_t>(outH) / (isEink4 ? 4 : 2));

    std::string cropTextCopy = cropText;
    return writePngRows(base, bpr, fmt, box, outW, outH, isEink4, isEink8, out, rowBuf.data(),
                        rowBytes, cropTextCopy.empty() ? nullptr : &cropTextCopy[0]);
}

#ifdef LUMBRE_HAVE_MUPDF
constexpr std::size_t kMuPdfMaxStore = static_cast<std::size_t>(64) * 1024u * 1024u;

#if defined(__GNUC__) || defined(__clang__)
__attribute__((noinline))
#endif
fz_context *mupdfCreateContext() {
    fz_context *ctx = fz_new_context(nullptr, nullptr, kMuPdfMaxStore);
    if (!ctx) {
        return nullptr;
    }
    volatile int ok = 0;
    fz_try(ctx) {
        fz_register_document_handlers(ctx);
        fz_set_aa_level(ctx, 8);
        ok = 1;
    }
    fz_catch(ctx) {
        ok = 0;
    }
    if (!ok) {
        fz_drop_context(ctx);
        return nullptr;
    }
    return ctx;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((noinline))
#endif
fz_document *mupdfOpenDoc(fz_context *ctx, const char *path) {
    fz_document *volatile doc = nullptr;
    fz_try(ctx) {
        doc = fz_open_document(ctx, path);
        if (doc && fz_needs_password(ctx, doc)) {
            fz_drop_document(ctx, doc);
            doc = nullptr;
        }
    }
    fz_catch(ctx) {
        fz_drop_document(ctx, doc);
        doc = nullptr;
    }
    return doc;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((noinline))
#endif
fz_pixmap *mupdfRenderToPixmap(fz_context *ctx, fz_document *doc, int page0, int scaleTo,
                               bool useGray, int maxDim, bool *outOutOfRange,
                               bool *outBadPageCount) {
    fz_page *volatile page = nullptr;
    fz_pixmap *volatile pix = nullptr;
    volatile int outOfRange = 0;
    volatile int badPageCount = 0;

    fz_try(ctx) {
        const int pageCount = fz_count_pages(ctx, doc);
        if (pageCount <= 0) {
            badPageCount = 1;
        } else if (page0 < 0 || page0 >= pageCount) {
            outOfRange = 1;
        } else {
            page = fz_load_page(ctx, doc, page0);
            const fz_rect bbox = fz_bound_page(ctx, page);
            const double rectW = static_cast<double>(bbox.x1 - bbox.x0);
            const double rectH = static_cast<double>(bbox.y1 - bbox.y0);
            if (std::isfinite(rectW) && std::isfinite(rectH) && rectW > 0.0 && rectH > 0.0) {
                const double maxDimPt = std::max(rectW, rectH);
                const double dpi =
                    (maxDimPt > 1.0) ? (static_cast<double>(scaleTo) * 72.0 / maxDimPt) : 150.0;
                if (std::isfinite(dpi) && dpi > 0.0) {
                    const float zoom = static_cast<float>(dpi / 72.0);
                    const fz_matrix ctm = fz_scale(zoom, zoom);
                    const fz_irect ibox = fz_round_rect(fz_transform_rect(bbox, ctm));
                    const int estW = ibox.x1 - ibox.x0;
                    const int estH = ibox.y1 - ibox.y0;
                    if (estW > 0 && estH > 0 && estW <= maxDim && estH <= maxDim) {
                        fz_colorspace *cs = useGray ? fz_device_gray(ctx) : fz_device_rgb(ctx);
                        pix = fz_new_pixmap_from_page(ctx, page, ctm, cs, 0);
                    }
                }
            }
        }
    }
    fz_always(ctx) {
        fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        fz_drop_pixmap(ctx, pix);
        pix = nullptr;
    }

    if (outOutOfRange) *outOutOfRange = (outOfRange != 0);
    if (outBadPageCount) *outBadPageCount = (badPageCount != 0);
    return pix;
}

enum class MuPdfStatus {
    Rendered,
    OutOfRange,
    Fallback,
};

struct CachedMuPdfDoc {
    std::string path;
    ino_t ino = 0;
    time_t mtime_sec = 0;
    long mtime_nsec = 0;
    off_t size = 0;
    fz_document *doc = nullptr;
};

class MuPdfDocCache {
public:
    MuPdfDocCache() : ctx_(mupdfCreateContext()) {}
    MuPdfDocCache(const MuPdfDocCache &) = delete;
    MuPdfDocCache &operator=(const MuPdfDocCache &) = delete;

    ~MuPdfDocCache() {
        for (auto &entry : items_) {
            if (ctx_ && entry.doc) {
                fz_drop_document(ctx_, entry.doc);
            }
            entry.doc = nullptr;
        }
        items_.clear();
        index_.clear();
        if (ctx_) {
            fz_drop_context(ctx_);
            ctx_ = nullptr;
        }
    }

    fz_context *context() const { return ctx_; }

    fz_document *get(const std::string &path) {
        if (!ctx_) {
            return nullptr;
        }
        struct stat st {};
        if (::stat(path.c_str(), &st) != 0) {
            return nullptr;
        }
        auto it = index_.find(path);
        if (it != index_.end()) {
            if (it->second->ino == st.st_ino &&
                it->second->mtime_sec == st.st_mtim.tv_sec &&
                it->second->mtime_nsec == st.st_mtim.tv_nsec &&
                it->second->size == st.st_size) {
                items_.splice(items_.begin(), items_, it->second);
                return it->second->doc;
            }
            evictIt(it);
        }
        fz_document *doc = mupdfOpenDoc(ctx_, path.c_str());
        if (!doc) {
            return nullptr;
        }
        CachedMuPdfDoc entry;
        entry.path = path;
        entry.ino = st.st_ino;
        entry.mtime_sec = st.st_mtim.tv_sec;
        entry.mtime_nsec = st.st_mtim.tv_nsec;
        entry.size = st.st_size;
        entry.doc = doc;
        items_.push_front(std::move(entry));
        index_[path] = items_.begin();
        while (items_.size() > kMaxOpenDocs) {
            auto last = items_.end();
            --last;
            fz_drop_document(ctx_, last->doc);
            index_.erase(last->path);
            items_.erase(last);
        }
        return items_.front().doc;
    }

    void evict(const std::string &path) {
        auto it = index_.find(path);
        if (it != index_.end()) {
            evictIt(it);
        }
    }

private:
    void evictIt(std::unordered_map<std::string, std::list<CachedMuPdfDoc>::iterator>::iterator it) {
        if (ctx_ && it->second->doc) {
            fz_drop_document(ctx_, it->second->doc);
        }
        items_.erase(it->second);
        index_.erase(it);
    }

    fz_context *ctx_ = nullptr;
    std::list<CachedMuPdfDoc> items_;
    std::unordered_map<std::string, std::list<CachedMuPdfDoc>::iterator> index_;
};

MuPdfStatus renderWithMuPdf(MuPdfDocCache &cache, const std::string &path, int page1, int scaleTo,
                            const std::string &mode, bool crop, std::vector<uint8_t> &pngBuf) {
    fz_context *ctx = cache.context();
    if (!ctx) {
        return MuPdfStatus::Fallback;
    }
    fz_document *doc = cache.get(path);
    if (!doc) {
        return MuPdfStatus::Fallback;
    }
    const bool useGray = (mode == "eink" || mode == "eink4" || mode == "eink8");
    bool outOfRange = false;
    bool badPageCount = false;
    fz_pixmap *pix =
        mupdfRenderToPixmap(ctx, doc, page1 - 1, scaleTo, useGray, kMaxRenderedDim, &outOfRange,
                            &badPageCount);
    if (badPageCount) {
        cache.evict(path);
        return MuPdfStatus::Fallback;
    }
    if (outOfRange) {
        return MuPdfStatus::OutOfRange;
    }
    if (!pix) {
        return MuPdfStatus::Fallback;
    }

    const int w = fz_pixmap_width(ctx, pix);
    const int h = fz_pixmap_height(ctx, pix);
    const std::ptrdiff_t stride = fz_pixmap_stride(ctx, pix);
    const int n = fz_pixmap_components(ctx, pix);
    const int alpha = fz_pixmap_alpha(ctx, pix);
    const uint8_t *samples = fz_pixmap_samples(ctx, pix);

    bool ok = false;
    if (samples && alpha == 0 && w > 0 && h > 0 && w <= kMaxRenderedDim && h <= kMaxRenderedDim &&
        stride > 0 && (n == 1 || n == 3) &&
        static_cast<std::size_t>(stride) >= static_cast<std::size_t>(w) * static_cast<std::size_t>(n)) {
        PixelView view;
        view.data = samples;
        view.width = w;
        view.height = h;
        view.bytesPerRow = stride;
        view.format = (n == 1) ? PixelFormat::Gray8 : PixelFormat::Rgb24;
        const CropBox box = crop ? detectCropBox(view) : CropBox{0, 0, w, h};
        const std::string cropText = crop ? formatCropText(box, w, h) : std::string();
        ok = encodePng(view, box, mode, pngBuf, cropText);
    }

    fz_drop_pixmap(ctx, pix);
    return ok ? MuPdfStatus::Rendered : MuPdfStatus::Fallback;
}
#endif  // LUMBRE_HAVE_MUPDF

}  // namespace

int main() {
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);

    DocCache cache;
#ifdef LUMBRE_HAVE_MUPDF
    MuPdfDocCache muCache;
#endif
    poppler::page_renderer renderer;
    renderer.set_render_hint(poppler::page_renderer::antialiasing, true);
    renderer.set_render_hint(poppler::page_renderer::text_antialiasing, true);

    std::string line;
    std::vector<uint8_t> pngBuf;
    bool lineTooLong = false;

    while (readBoundedLine(std::cin, line, kMaxLineLen, lineTooLong)) {
        if (lineTooLong) {
            std::cout << "ERR line-too-long\n" << std::flush;
            continue;
        }
        if (!line.empty() && line.back() == '\r') {
            line.pop_back();
        }
        if (line == "PING") {
            std::cout << "PONG\n" << std::flush;
            continue;
        }
        if (line == "INFO") {
#ifdef LUMBRE_HAVE_MUPDF
            std::cout << "INFO backend=mupdf fallback=poppler\n" << std::flush;
#else
            std::cout << "INFO backend=poppler\n" << std::flush;
#endif
            continue;
        }
        if (line.rfind("RENDER ", 0) == 0) {
            std::istringstream iss(line.substr(7));
            int page1 = 0;
            int scaleTo = 1500;
            std::string mode;
            int cropFlag = 0;
            if (!(iss >> page1 >> scaleTo >> mode >> cropFlag)) {
                std::cout << "ERR bad-args\n" << std::flush;
                continue;
            }
            if (cropFlag != 0 && cropFlag != 1) {
                std::cout << "ERR invalid-crop-flag\n" << std::flush;
                continue;
            }
            std::string path;
            std::getline(iss, path);
            if (!path.empty() && path.front() == ' ') {
                path.erase(0, 1);
            }
            if (page1 < 1 || path.empty()) {
                std::cout << "ERR invalid-page-or-path\n" << std::flush;
                continue;
            }
            scaleTo = std::clamp(scaleTo, 200, 3200);
            if (mode != "rgb" && mode != "eink" && mode != "eink4" && mode != "eink8") {
                std::cout << "ERR invalid-format\n" << std::flush;
                continue;
            }

#ifdef LUMBRE_HAVE_MUPDF
            const MuPdfStatus muStatus =
                renderWithMuPdf(muCache, path, page1, scaleTo, mode, cropFlag != 0, pngBuf);
            if (muStatus == MuPdfStatus::Rendered) {
                std::cout << "OK " << pngBuf.size() << "\n";
                std::cout.write(reinterpret_cast<const char *>(pngBuf.data()),
                                static_cast<std::streamsize>(pngBuf.size()));
                std::cout.flush();
                continue;
            }
            if (muStatus == MuPdfStatus::OutOfRange) {
                std::cout << "ERR page-out-of-range\n" << std::flush;
                continue;
            }
#endif

            poppler::document *doc = cache.get(path);
            if (!doc) {
                std::cout << "ERR open-failed\n" << std::flush;
                continue;
            }
            if (page1 > doc->pages()) {
                std::cout << "ERR page-out-of-range\n" << std::flush;
                continue;
            }
            std::unique_ptr<poppler::page> page(doc->create_page(page1 - 1));
            if (!page) {
                std::cout << "ERR page-load-failed\n" << std::flush;
                continue;
            }
            const poppler::rectf rect = page->page_rect();
            const double rectW = rect.width();
            const double rectH = rect.height();
            if (!std::isfinite(rectW) || !std::isfinite(rectH) || rectW <= 0.0 || rectH <= 0.0) {
                std::cout << "ERR invalid-page-geometry\n" << std::flush;
                continue;
            }
            const double maxDimPt = std::max(rectW, rectH);
            const double dpi = (maxDimPt > 1.0) ? (static_cast<double>(scaleTo) * 72.0 / maxDimPt) : 150.0;
            if (!std::isfinite(dpi) || dpi <= 0.0) {
                std::cout << "ERR invalid-dpi\n" << std::flush;
                continue;
            }

            renderer.set_image_format(poppler::image::format_argb32);
            const poppler::image img = renderer.render_page(page.get(), dpi, dpi);
            if (!img.is_valid()) {
                std::cout << "ERR render-failed\n" << std::flush;
                continue;
            }
            if (img.width() <= 0 || img.height() <= 0 ||
                img.width() > kMaxRenderedDim || img.height() > kMaxRenderedDim) {
                std::cout << "ERR rendered-dimension-limit\n" << std::flush;
                continue;
            }
            PixelView view;
            if (!toPixelView(img, view)) {
                std::cout << "ERR render-failed\n" << std::flush;
                continue;
            }
            CropBox box = cropFlag ? detectCropBox(view) : CropBox{0, 0, view.width, view.height};
            const std::string cropText =
                cropFlag ? formatCropText(box, view.width, view.height) : std::string();
            if (!encodePng(view, box, mode, pngBuf, cropText)) {
                std::cout << "ERR png-encode-failed\n" << std::flush;
                continue;
            }
            std::cout << "OK " << pngBuf.size() << "\n";
            std::cout.write(reinterpret_cast<const char *>(pngBuf.data()),
                            static_cast<std::streamsize>(pngBuf.size()));
            std::cout.flush();
            continue;
        }
        std::cout << "ERR unknown-command\n" << std::flush;
    }
    return 0;
}
