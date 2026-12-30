#include "pageimageprovider.h"

#include <QMutexLocker>

PageImageCache::PageImageCache(qsizetype maxBytes)
    : m_maxBytes(qMax<qsizetype>(1024, maxBytes)) {}

void PageImageCache::setMaxBytes(qsizetype maxBytes) {
    QMutexLocker locker(&m_mutex);
    m_maxBytes = qMax<qsizetype>(1024, maxBytes);
    while (m_bytesUsed > m_maxBytes && !m_items.empty()) {
        auto last = m_items.end();
        --last;
        m_bytesUsed = qMax<qsizetype>(0, m_bytesUsed - last->bytes);
        m_index.remove(last->key);
        m_items.erase(last);
    }
}

qsizetype PageImageCache::maxBytes() const {
    QMutexLocker locker(&m_mutex);
    return m_maxBytes;
}

qsizetype PageImageCache::bytesUsed() const {
    QMutexLocker locker(&m_mutex);
    return m_bytesUsed;
}

int PageImageCache::count() const {
    QMutexLocker locker(&m_mutex);
    return static_cast<int>(m_items.size());
}

bool PageImageCache::contains(const QString &key) const {
    QMutexLocker locker(&m_mutex);
    return m_index.contains(key);
}

QImage PageImageCache::get(const QString &key) {
    QMutexLocker locker(&m_mutex);
    auto it = m_index.find(key);
    if (it == m_index.end()) {
        return QImage();
    }
    m_items.splice(m_items.begin(), m_items, it.value());
    return it.value()->image;
}

quint64 PageImageCache::currentGeneration() const {
    QMutexLocker locker(&m_mutex);
    return m_generation;
}

bool PageImageCache::insertLocked(const QString &key, const QImage &image, qsizetype bytes) {
    // Reject single images larger than half the cache budget.
    if (bytes > qMax<qsizetype>(1, m_maxBytes / 2)) {
        return false;
    }
    auto existing = m_index.find(key);
    if (existing != m_index.end()) {
        m_bytesUsed = qMax<qsizetype>(0, m_bytesUsed - existing.value()->bytes);
        m_items.erase(existing.value());
        m_index.erase(existing);
    }
    m_items.push_front(Entry{key, image, bytes});
    m_index.insert(key, m_items.begin());
    m_bytesUsed += bytes;

    while (m_bytesUsed > m_maxBytes && !m_items.empty()) {
        auto last = m_items.end();
        --last;
        m_bytesUsed = qMax<qsizetype>(0, m_bytesUsed - last->bytes);
        m_index.remove(last->key);
        m_items.erase(last);
    }
    return true;
}

bool PageImageCache::insert(const QString &key, const QImage &image) {
    if (key.isEmpty() || image.isNull()) {
        return false;
    }
    const qsizetype bytes = image.sizeInBytes();
    if (bytes <= 0) {
        return false;
    }
    QMutexLocker locker(&m_mutex);
    return insertLocked(key, image, bytes);
}

bool PageImageCache::insertForGeneration(const QString &key, const QImage &image, quint64 generation) {
    if (key.isEmpty() || image.isNull()) {
        return false;
    }
    const qsizetype bytes = image.sizeInBytes();
    if (bytes <= 0) {
        return false;
    }
    QMutexLocker locker(&m_mutex);
    if (generation != m_generation) {
        return false;
    }
    return insertLocked(key, image, bytes);
}

void PageImageCache::clear() {
    QMutexLocker locker(&m_mutex);
    m_items.clear();
    m_index.clear();
    m_bytesUsed = 0;
    ++m_generation;
}

PageImageProvider::PageImageProvider(PageImageCache *cache)
    : QQuickImageProvider(QQuickImageProvider::Image), m_cache(cache) {}

QImage PageImageProvider::requestImage(const QString &id, QSize *size, const QSize &requestedSize) {
    QImage img = m_cache ? m_cache->get(id) : QImage();
    if (!img.isNull() && requestedSize.isValid() && !requestedSize.isEmpty() && requestedSize != img.size()) {
        img = img.scaled(requestedSize, Qt::KeepAspectRatio, Qt::SmoothTransformation);
    }
    if (size) {
        *size = img.size();
    }
    return img;
}
