#include "mediacontrols.h"
#include "controller.h"

#include <QDBusAbstractAdaptor>
#include <QDBusConnection>
#include <QDBusMessage>
#include <QDBusObjectPath>
#include <QQuickWindow>

namespace {
const auto service = QStringLiteral("org.mpris.MediaPlayer2.Lumbre");
const auto path = QStringLiteral("/org/mpris/MediaPlayer2");
const auto rootInterface = QStringLiteral("org.mpris.MediaPlayer2");
const auto playerInterface = QStringLiteral("org.mpris.MediaPlayer2.Player");

class MediaRoot : public QDBusAbstractAdaptor {
    Q_OBJECT
    Q_CLASSINFO("D-Bus Interface", "org.mpris.MediaPlayer2")
    Q_PROPERTY(QString Identity READ identity CONSTANT)
    Q_PROPERTY(QString DesktopEntry READ desktopEntry CONSTANT)
    Q_PROPERTY(bool CanRaise READ canRaise CONSTANT)
    Q_PROPERTY(bool CanQuit READ canQuit CONSTANT)
    Q_PROPERTY(bool HasTrackList READ hasTrackList CONSTANT)
    Q_PROPERTY(QStringList SupportedUriSchemes READ supported CONSTANT)
    Q_PROPERTY(QStringList SupportedMimeTypes READ supported CONSTANT)

public:
    MediaRoot(QObject *parent, QQuickWindow *window) : QDBusAbstractAdaptor(parent), m_window(window) {}
    QString identity() const { return QStringLiteral("Lumbre"); }
    QString desktopEntry() const { return QStringLiteral("lector-native"); }
    bool canRaise() const { return true; }
    bool canQuit() const { return false; }
    bool hasTrackList() const { return false; }
    QStringList supported() const { return {}; }

public slots:
    void Raise() {
        m_window->setWindowStates(m_window->windowStates() & ~Qt::WindowMinimized);
        m_window->show();
        m_window->raise();
        m_window->requestActivate();
    }

private:
    QQuickWindow *m_window;
};

class MediaPlayer : public QDBusAbstractAdaptor {
    Q_OBJECT
    Q_CLASSINFO("D-Bus Interface", "org.mpris.MediaPlayer2.Player")
    Q_PROPERTY(QString PlaybackStatus READ playbackStatus)
    Q_PROPERTY(QVariantMap Metadata READ metadata)
    Q_PROPERTY(bool CanControl READ canControl CONSTANT)
    Q_PROPERTY(bool CanPlay READ canPlay)
    Q_PROPERTY(bool CanPause READ canPause)
    Q_PROPERTY(bool CanGoNext READ canGoNext)
    Q_PROPERTY(bool CanGoPrevious READ canGoPrevious)
    Q_PROPERTY(bool CanSeek READ canSeek CONSTANT)
    Q_PROPERTY(double MinimumRate READ minimumRate CONSTANT)
    Q_PROPERTY(double MaximumRate READ maximumRate CONSTANT)
    Q_PROPERTY(double Rate READ rate WRITE setRate)
    Q_PROPERTY(qlonglong Position READ position)

public:
    MediaPlayer(QObject *parent, Controller *reader) : QDBusAbstractAdaptor(parent), m_reader(reader) {
        connect(reader, &Controller::readyChanged, this, &MediaPlayer::publish);
        connect(reader, &Controller::modeChanged, this, &MediaPlayer::publish);
        connect(reader, &Controller::titleChanged, this, &MediaPlayer::publish);
        connect(reader, &Controller::sizeChanged, this, &MediaPlayer::publish);
        connect(reader, &Controller::positionChanged, this, &MediaPlayer::publish);
        connect(reader, &Controller::playingChanged, this, &MediaPlayer::publish);
        connect(reader, &Controller::conversationChanged, this, &MediaPlayer::publish);
        connect(reader, &Controller::playbackSpeedChanged, this, &MediaPlayer::publish);
    }

    QString playbackStatus() const {
        if (m_reader->mode() == QStringLiteral("reading") || m_reader->playing())
            return QStringLiteral("Playing");
        return playable() && m_reader->mode() != QStringLiteral("finished")
            ? QStringLiteral("Paused") : QStringLiteral("Stopped");
    }

    QVariantMap metadata() const {
        if (!playable())
            return {};
        return {
            {QStringLiteral("mpris:trackid"), QVariant::fromValue(QDBusObjectPath(
                QStringLiteral("/org/mpris/MediaPlayer2/Track/%1").arg(m_reader->position())))},
            {QStringLiteral("xesam:title"), m_reader->title().left(256)},
            {QStringLiteral("lumbre:fragment"), m_reader->position() + 1},
            {QStringLiteral("lumbre:fragments"), m_reader->size()},
            {QStringLiteral("lumbre:speed"), m_reader->playbackSpeed()},
        };
    }

    bool canControl() const { return true; }
    bool canPlay() const { return playable(); }
    bool canPause() const { return playable(); }
    bool canGoNext() const { return playable() && m_reader->position() + 1 < m_reader->size(); }
    bool canGoPrevious() const { return playable() && m_reader->position() > 0; }
    bool canSeek() const { return false; }
    double minimumRate() const { return 0.75; }
    double maximumRate() const { return 2.0; }
    double rate() const { return m_reader->playbackSpeed(); }
    void setRate(double value) { m_reader->setPlaybackSpeed(value); }
    qlonglong position() const { return 0; }

public slots:
    void Play() { if (canPlay()) m_reader->play(); }
    void Pause() { if (canPause()) m_reader->pause(); }
    void PlayPause() { if (canPlay()) m_reader->toggle(); }
    void Stop() { Pause(); }
    void Next() { if (canGoNext()) m_reader->nextPart(); }
    void Previous() { if (canGoPrevious()) m_reader->previousPart(); }
    void CycleSpeed() { m_reader->cyclePlaybackSpeed(); }

private:
    bool playable() const { return m_reader->ready() && m_reader->size() > 0; }

    void publish() {
        const QVariantMap all{
            {QStringLiteral("PlaybackStatus"), playbackStatus()}, {QStringLiteral("Metadata"), metadata()},
            {QStringLiteral("CanPlay"), canPlay()}, {QStringLiteral("CanPause"), canPause()},
            {QStringLiteral("CanGoNext"), canGoNext()}, {QStringLiteral("CanGoPrevious"), canGoPrevious()},
            {QStringLiteral("Rate"), rate()},
        };
        QVariantMap changed;
        for (auto it = all.cbegin(); it != all.cend(); ++it) {
            if (m_last.value(it.key()) != it.value())
                changed.insert(it.key(), it.value());
        }
        if (changed.isEmpty())
            return;
        m_last = all;
        auto signal = QDBusMessage::createSignal(path, QStringLiteral("org.freedesktop.DBus.Properties"),
                                                  QStringLiteral("PropertiesChanged"));
        signal << playerInterface << changed << QStringList{};
        QDBusConnection::sessionBus().send(signal);
    }

    Controller *m_reader;
    QVariantMap m_last;
};
} // namespace

bool raiseRunningReader() {
    auto message = QDBusMessage::createMethodCall(service, path, rootInterface, QStringLiteral("Raise"));
    return QDBusConnection::sessionBus().call(message, QDBus::Block, 1000).type() == QDBusMessage::ReplyMessage;
}

bool installMediaControls(Controller *reader, QQuickWindow *window) {
    auto bus = QDBusConnection::sessionBus();
    auto *object = new QObject(window);
    new MediaRoot(object, window);
    new MediaPlayer(object, reader);
    if (!bus.registerObject(path, object, QDBusConnection::ExportAdaptors)) {
        delete object;
        return false;
    }
    if (!bus.registerService(service)) {
        bus.unregisterObject(path);
        delete object;
        return false;
    }
    return true;
}

#include "mediacontrols.moc"
