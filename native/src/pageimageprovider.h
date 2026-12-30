#pragma once

#include <QHash>
#include <QImage>
#include <QMutex>
#include <QQuickImageProvider>
#include <QSize>
#include <QString>

#include <list>

// Thread-safe LRU cache for decoded QImage pages bounded strictly by total byte budget.
// Single images exceeding maxBytes / 2 are rejected (avoiding cache thrashing).
class PageImageCache {
public:
    explicit PageImageCache(qsizetype maxBytes = 64 * 1024 * 1024);

    void setMaxBytes(qsizetype maxBytes);
    qsizetype maxBytes() const;
    qsizetype bytesUsed() const;
    int count() const;

    bool contains(const QString &key) const;
    QImage get(const QString &key);
    quint64 currentGeneration() const;
    bool insert(const QString &key, const QImage &image);
    bool insertForGeneration(const QString &key, const QImage &image, quint64 generation);
    void clear();

private:
    struct Entry {
        QString key;
        QImage image;
        qsizetype bytes = 0;
    };

    bool insertLocked(const QString &key, const QImage &image, qsizetype bytes);

    mutable QMutex m_mutex;
    qsizetype m_maxBytes;
    qsizetype m_bytesUsed = 0;
    quint64 m_generation = 0;
    std::list<Entry> m_items;
    QHash<QString, std::list<Entry>::iterator> m_index;
};

// QQuickImageProvider backed by a shared PageImageCache.
class PageImageProvider : public QQuickImageProvider {
public:
    explicit PageImageProvider(PageImageCache *cache);

    QImage requestImage(const QString &id, QSize *size, const QSize &requestedSize) override;

private:
    PageImageCache *m_cache;
};
