#include "controller.h"
#include "filepicker.h"
#include "microphoneinput.h"
#include "portalfilepicker.h"
#include "voicecommand.h"
#include "voiceinput.h"

#include <QClipboard>
#include <QColor>
#include <QDateTime>
#include <algorithm>
#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QSaveFile>
#include <QFutureWatcher>
#include <QGuiApplication>
#include <QHash>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QMetaObject>
#include <QNetworkAccessManager>
#include <QNetworkReply>
#include <QNetworkRequest>
#include <QProcess>
#include <QRegularExpression>
#include <QSettings>
#include <QtConcurrent/QtConcurrentRun>
#include <QUrlQuery>
#include <QDesktopServices>
#include <QAudioSource>
#include <QAudioFormat>
#include <QMediaDevices>
#include <QIODevice>
#include <QUuid>
#include <QtEndian>

#ifdef Q_OS_LINUX
#include <csignal>
#include <sys/prctl.h>
#endif

namespace {

QSettings readerSettings() {
    return QSettings(QSettings::IniFormat, QSettings::UserScope,
                     QStringLiteral("Lumbre"), QStringLiteral("lector-native"));
}

bool validProvider(const QString &provider) {
    return provider == QStringLiteral("mock") || provider == QStringLiteral("ollama")
        || provider == QStringLiteral("gemini") || provider == QStringLiteral("openai_compat")
        || provider == QStringLiteral("local_cli") || provider == QStringLiteral("api")
        || provider == QStringLiteral("chatgpt");
}

QString modelSetting(const QString &provider) {
    return QStringLiteral("models/") + provider;
}

// The launcher waits five seconds for the same line.
constexpr int defaultReadinessTimeout = 5000;

// Voice conversation tuning. The capture is already mono 16 kHz signed 16-bit,
// so 3200 bytes are 100 ms and 32000 bytes are one second (50 chunks = 5 s).
constexpr int wakeChunkBytes = 3200;
constexpr int wakeQueueLimit = 50;
constexpr int questionSilenceMs = 900;
constexpr int questionNoSpeechMs = 5000;
constexpr int questionMaximumMs = 13000;
constexpr int questionLevel = 300;

int averageLevel(const QByteArray &pcm) {
    const int samples = pcm.size() / 2;
    if (samples <= 0)
        return 0;
    qint64 total = 0;
    const char *data = pcm.constData();
    for (int i = 0; i < samples; ++i)
        total += qAbs(qFromLittleEndian<qint16>(data + 2 * i));
    return int(total / samples);
}

int durationMs(int bytes) {
    return bytes * 1000 / 32000;
}

QHash<const Controller *, QList<QPointer<QNetworkReply>>> &inflightPrefetchReplies() {
    static QHash<const Controller *, QList<QPointer<QNetworkReply>>> map;
    return map;
}

void trackPrefetchReply(const Controller *owner, QNetworkReply *reply) {
    inflightPrefetchReplies()[owner].append(reply);
}

void untrackPrefetchReply(const Controller *owner, QNetworkReply *reply) {
    auto it = inflightPrefetchReplies().find(owner);
    if (it == inflightPrefetchReplies().end())
        return;
    auto &list = it.value();
    for (auto lit = list.begin(); lit != list.end(); ) {
        if (!(*lit) || lit->data() == reply)
            lit = list.erase(lit);
        else
            ++lit;
    }
    if (list.isEmpty())
        inflightPrefetchReplies().erase(it);
}

void abortPrefetchReplies(const Controller *owner) {
    auto it = inflightPrefetchReplies().find(owner);
    if (it == inflightPrefetchReplies().end())
        return;
    const QList<QPointer<QNetworkReply>> replies = std::move(it.value());
    inflightPrefetchReplies().erase(it);
    for (const QPointer<QNetworkReply> &reply : replies) {
        if (reply)
            reply->abort();
    }
}

} // namespace

Controller::Controller(QObject *parent)
    : QObject(parent),
      m_network(new QNetworkAccessManager(this)),
      m_pageImageCache(std::make_shared<PageImageCache>()) {
    auto settings = readerSettings();
    if (settings.value(QStringLiteral("voiceMode")).toString() == QStringLiteral("cloud"))
        m_voiceMode = QStringLiteral("cloud");
    const QString provider = settings.value(QStringLiteral("provider")).toString();
    if (validProvider(provider))
        m_provider = provider;
    m_selectedModel = settings.value(modelSetting(m_provider)).toString();
    const double savedSpeed = settings.value(QStringLiteral("playbackSpeed"), 1.0).toDouble();
    m_playbackSpeed = qBound(0.75, savedSpeed, 2.0);
    m_einkMode = settings.value(QStringLiteral("einkMode"), false).toBool();
    m_autocrop = settings.value(QStringLiteral("autocrop"), false).toBool();
    m_spreadMode = settings.value(QStringLiteral("spreadMode"), false).toBool();
    const QString savedTheme = settings.value(QStringLiteral("readingTheme"), QStringLiteral("dark")).toString();
    if (savedTheme == QStringLiteral("sepia") || savedTheme == QStringLiteral("paper") || savedTheme == QStringLiteral("dark"))
        m_readingTheme = savedTheme;
    m_readingFontSize = qBound(18, settings.value(QStringLiteral("readingFontSize"), 26).toInt(), 36);
    m_readingLineHeight = qBound(1.15, settings.value(QStringLiteral("readingLineHeight"), 1.35).toDouble(), 1.85);
    const QString savedFontFamily = settings.value(QStringLiteral("readingFontFamily"), QStringLiteral("sans")).toString();
    if (savedFontFamily == QStringLiteral("serif") || savedFontFamily == QStringLiteral("mono") || savedFontFamily == QStringLiteral("sans"))
        m_readingFontFamily = savedFontFamily;
    m_readingWidthCh = qBound(40, settings.value(QStringLiteral("readingWidthCh"), 64).toInt(), 120);
    const QString savedAlign = settings.value(QStringLiteral("readingAlign"), QStringLiteral("left")).toString();
    if (savedAlign == QStringLiteral("justify") || savedAlign == QStringLiteral("left"))
        m_readingAlign = savedAlign;

    const QString root = QString::fromUtf8(LECTOR_ROOT);
    QString python = root + QStringLiteral("/.venv/bin/python");
    if (!QFileInfo::exists(python))
        python = QStringLiteral("python3");
    m_program = python;
    m_arguments = {root + QStringLiteral("/app.py"), QStringLiteral("--desktop")};
    m_directory = root;

    m_server = new QProcess(this);
    m_server->setProcessChannelMode(QProcess::SeparateChannels);
#ifdef Q_OS_LINUX
    // If this window dies without running its destructor (a compositor logout,
    // SIGKILL), the kernel terminates the service too, so a closed window never
    // leaves the library locked.
    m_server->setChildProcessModifier([] { ::prctl(PR_SET_PDEATHSIG, SIGTERM); });
#endif
    connect(m_server, &QProcess::readyReadStandardOutput, this, &Controller::readReadiness);
    connect(m_server, &QProcess::finished, this, [this] {
        if (m_stopping)
            return;
        const QString detail = QString::fromUtf8(m_server->readAllStandardError()).trimmed();
        fail(detail.isEmpty() ? tr("El servidor local se cerró.") : detail);
    });
    connect(m_server, &QProcess::errorOccurred, this, [this](QProcess::ProcessError error) {
        if (error == QProcess::FailedToStart && !m_stopping)
            fail(tr("No se pudo iniciar el servicio local."));
    });

    m_readyTimeout.setSingleShot(true);
    m_readyTimeout.setInterval(defaultReadinessTimeout);
    connect(&m_readyTimeout, &QTimer::timeout, this, [this] {
        fail(tr("El servidor local no confirmó el arranque a tiempo."));
    });

    m_narrationRetry.setSingleShot(true);
    m_narrationRetry.setInterval(500);
    connect(&m_narrationRetry, &QTimer::timeout, this, &Controller::pumpNarration);
    // A light periodic catalog read so books imported by another process show
    // up without touching the open book or its controls.
    m_libraryRefresh.setInterval(30000);
    connect(&m_libraryRefresh, &QTimer::timeout, this, &Controller::refreshLibrary);
    m_questionLimit.setSingleShot(true);
    connect(&m_questionLimit, &QTimer::timeout, this, &Controller::endVoiceQuestion);
    m_progressTimer.setSingleShot(true);
    m_progressTimer.setInterval(250);
    connect(&m_progressTimer, &QTimer::timeout, this, &Controller::saveProgress);
    m_statsTimer.setInterval(60000);
    connect(&m_statsTimer, &QTimer::timeout, this, &Controller::sendStatsHeartbeat);

    m_searchDebounce.setSingleShot(true);
    m_searchDebounce.setInterval(120);
    connect(&m_searchDebounce, &QTimer::timeout, this, [this] {
        executeSearchBook(m_pendingSearch);
    });
    m_audioDirectory.setAutoRemove(true);
    m_filePicker = new PortalFilePicker(this);
    m_voiceInput = new MicrophoneInput(this);
    connect(m_voiceInput, &VoiceInput::audioChunk, this, &Controller::onVoiceChunk);
    connect(m_voiceInput, &VoiceInput::inputError, this, &Controller::onVoiceInputError);
}

Controller::~Controller() {
    cancelConversation(false);
    stopRecording();
    abortPrefetchReplies(this);
    stopServer();
}

void Controller::startRecording() {
    if (!m_ready || m_recording)
        return;
    if (m_conversationState != QStringLiteral("waiting")
        && m_conversationState != QStringLiteral("off"))
        cancelConversation(true);
    ++m_revision;
    QAudioFormat format;
    format.setSampleRate(16000);
    format.setChannelCount(1);
    format.setSampleFormat(QAudioFormat::Int16);
    const QAudioDevice device = QMediaDevices::defaultAudioInput();
    if (device.isNull() || !device.isFormatSupported(format)) {
        setError(tr("No hay un micrófono compatible disponible."));
        return;
    }
    m_pcm.clear();
    m_audioCapture = new QAudioSource(device, format, this);
    m_captureDevice = m_audioCapture->start();
    if (!m_captureDevice) {
        delete m_audioCapture;
        m_audioCapture = nullptr;
        setError(tr("No se pudo iniciar la captura del micrófono."));
        return;
    }
    connect(m_captureDevice, &QIODevice::readyRead, this, [this] {
        if (!m_captureDevice)
            return;
        const QByteArray chunk = m_captureDevice->readAll();
        constexpr qsizetype maxBytes = 640000; // 20 s at 16 kHz, mono, signed 16-bit.
        if (m_pcm.size() + chunk.size() > maxBytes) {
            m_pcm += chunk.left(maxBytes - m_pcm.size());
            stopRecording();
            return;
        }
        m_pcm += chunk;
    });
    m_captureLimit.setSingleShot(true);
    connect(&m_captureLimit, &QTimer::timeout, this, &Controller::stopRecording);
    m_captureLimit.start(20000);
    m_recording = true;
    emit recordingChanged();
    setError({});
}

void Controller::stopRecording() {
    if (m_captureDevice) {
        disconnect(m_captureDevice, nullptr, this, nullptr);
        m_captureDevice->close();
        m_captureDevice = nullptr;
    }
    m_captureLimit.stop();
    if (m_audioCapture) {
        m_audioCapture->stop();
        m_audioCapture->deleteLater();
        m_audioCapture = nullptr;
    }
    if (m_recording) {
        m_recording = false;
        emit recordingChanged();
    }
    if (!m_pcm.isEmpty() && m_ready) {
        const int revision = ++m_revision;
        QProcess *encoder = new QProcess(this);
        connect(encoder, qOverload<int, QProcess::ExitStatus>(&QProcess::finished),
                this, [this, encoder, revision](int code, QProcess::ExitStatus status) {
            const QByteArray webm = encoder->readAllStandardOutput();
            const QString failure = QString::fromUtf8(encoder->readAllStandardError()).trimmed();
            encoder->deleteLater();
            if (revision != m_revision || !m_ready)
                return;
            if (code != 0 || status != QProcess::NormalExit || webm.isEmpty()) {
                setError(failure.isEmpty() ? tr("No se pudo preparar el audio del micrófono.") : failure);
                return;
            }
            QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/transcribe"))));
            request.setTransferTimeout(30000);
            request.setRawHeader("Origin", m_base.toString().toUtf8());
            QNetworkReply *reply = m_network->post(request, webm);
            connect(reply, &QNetworkReply::finished, this, [this, reply, revision] {
                reply->deleteLater();
                if (revision != m_revision || !m_ready)
                    return;
                if (reply->error() != QNetworkReply::NoError) {
                    const QString detail = QJsonDocument::fromJson(reply->readAll()).object()
                                               .value(QStringLiteral("error")).toString().trimmed();
                    setError(detail.isEmpty() ? tr("No se pudo transcribir el audio.") : detail);
                    return;
                }
                const QString text = QJsonDocument::fromJson(reply->readAll()).object()
                                         .value(QStringLiteral("text")).toString();
                handleTranscript(text);
                if (m_conversationEnabled && m_mode == QStringLiteral("reading")
                    && m_conversationState == QStringLiteral("waiting"))
                    beginConversationListening();
            });
        });
        encoder->start(QStringLiteral("ffmpeg"), {QStringLiteral("-nostdin"), QStringLiteral("-hide_banner"),
            QStringLiteral("-loglevel"), QStringLiteral("error"), QStringLiteral("-f"), QStringLiteral("s16le"),
            QStringLiteral("-ar"), QStringLiteral("16000"), QStringLiteral("-ac"), QStringLiteral("1"),
            QStringLiteral("-i"), QStringLiteral("pipe:0"), QStringLiteral("-c:a"), QStringLiteral("libopus"),
            QStringLiteral("-f"), QStringLiteral("webm"), QStringLiteral("pipe:1")});
        connect(encoder, &QProcess::started, encoder, [encoder, pcm = std::move(m_pcm)] {
            encoder->write(pcm);
            encoder->closeWriteChannel();
        });
    }
    m_pcm.clear();
}

void Controller::handleTranscript(const QString &text) {
    if (!m_ready) {
        if (m_transcript != text) {
            m_transcript = text;
            emit transcriptChanged();
        }
        return;
    }

    const VoiceCommand::OpenRequest request = VoiceCommand::parseOpenCommand(text);
    if (!request.isCommand) {
        // Ordinary dictation keeps its previous path: the editable question
        // field receives the text and nothing is sent automatically.
        if (m_transcript != text) {
            m_transcript = text;
            emit transcriptChanged();
        }
        setCommandFeedback({});
        return;
    }

    // A command is not dictation: leave the question field (and any selection
    // inside it) untouched by publishing an empty transcript.
    if (!m_transcript.isEmpty()) {
        m_transcript.clear();
        emit transcriptChanged();
    }

    const VoiceCommand::Resolution resolution = VoiceCommand::resolveOpen(request, m_library);
    switch (resolution.status) {
    case VoiceCommand::Resolution::Match:
        openBook(resolution.id);
        setCommandFeedback(tr("Abriendo «%1».").arg(resolution.title));
        break;
    case VoiceCommand::Resolution::Ambiguous: {
        QString names = resolution.candidates.mid(0, 3).join(QStringLiteral(", "));
        if (resolution.candidates.size() > 3)
            names += tr(" y %1 más").arg(resolution.candidates.size() - 3);
        setCommandFeedback(tr("Hay varios libros que coinciden con «%1»: %2. Decí el título completo.")
                               .arg(resolution.query, names));
        break;
    }
    case VoiceCommand::Resolution::NoMatch:
        setCommandFeedback(tr("No encontré «%1» en la biblioteca local.").arg(resolution.query));
        break;
    case VoiceCommand::Resolution::NoQuery:
        setCommandFeedback(tr("Decí el título del libro después de «abrí»."));
        break;
    case VoiceCommand::Resolution::NoCatalog:
        setCommandFeedback(tr("La biblioteca local todavía no tiene libros."));
        break;
    case VoiceCommand::Resolution::NotACommand:
        break;
    }
}

void Controller::setFilePicker(FilePicker *picker) {
    m_filePicker = picker;
}

void Controller::setVoiceInput(VoiceInput *input) {
    if (!input || input == m_voiceInput)
        return;
    cancelConversation(false);
    disconnect(m_voiceInput, nullptr, this, nullptr);
    m_voiceInput = input;
    connect(m_voiceInput, &VoiceInput::audioChunk, this, &Controller::onVoiceChunk);
    connect(m_voiceInput, &VoiceInput::inputError, this, &Controller::onVoiceInputError);
    emit conversationChanged();
}

bool Controller::conversationAvailable() const {
    return m_ready && m_wakeAvailable && m_voiceInput && m_voiceInput->available();
}

void Controller::setServerCommand(const QString &program, const QStringList &arguments, const QString &directory) {
    m_program = program;
    m_arguments = arguments;
    m_directory = directory;
}

void Controller::setReadinessTimeout(int milliseconds) {
    m_readyTimeout.setInterval(milliseconds);
}

void Controller::setLibraryRefreshInterval(int milliseconds) {
    m_libraryRefresh.setInterval(milliseconds);
}

QString Controller::text() const {
    return m_parts.value(m_position).toMap().value(QStringLiteral("text")).toString();
}

int Controller::page() const {
    return m_parts.value(m_position).toMap().value(QStringLiteral("page")).toInt();
}

QString Controller::blockType() const {
    return m_parts.value(m_position).toMap().value(QStringLiteral("block_type")).toString();
}

QVariantMap Controller::pageWords() const {
    return m_pageWordsCache.value(page());
}

QVariantMap Controller::pageWordsFor(int pageNum) const {
    return m_pageWordsCache.value(pageNum);
}

void Controller::clearTableSummary() {
    setTableSummaryText({});
}

void Controller::seekBlockFragment(int fragmentIdx) {
    if (fragmentIdx >= 0 && fragmentIdx < m_parts.size())
        seek(fragmentIdx);
}

void Controller::start() {
    if (m_starting || m_ready)
        return;
    m_starting = true;
    m_stopping = false;
    cancelConversation(false);
    m_stdout.clear();
    resetNarration();
    clearAudio();
    setError({});
    setTitle({});
    setPages(1);
    setParts({});
    setPosition(0);
    setMode(QStringLiteral("loading"));
    setCommandFeedback({});
    setHighlight(QStringLiteral("{\"locatable\":false}"));

    m_server->setWorkingDirectory(m_directory);
    m_server->start(m_program, m_arguments);
    m_readyTimeout.start();
}

void Controller::stop() {
    m_stopping = true;
    m_starting = false;
    if (m_progressDirty && m_ready)
        saveProgress();
    cancelConversation(false);
    setReady(false);
    resetNarration();
    if (m_backgroundNarration)
        m_backgroundNarration->abort();
    if (m_speech) {
        m_speech->abort();
        m_speech = nullptr;
    }
    clearAudio();
    stopServer();
    emit serverStopped();
}

void Controller::stopServer() {
    m_stopping = true;
    m_readyTimeout.stop();
    m_libraryRefresh.stop();
    if (m_libraryReply) {
        m_libraryReply->abort();
        m_libraryReply = nullptr;
    }
    if (m_highlightReply) {
        QNetworkReply *stale = m_highlightReply;
        m_highlightReply = nullptr;
        stale->abort();
    }
    if (m_searchReply) {
        m_searchReply->abort();
        m_searchReply = nullptr;
    }
    if (m_pageBlocksReply) {
        m_pageBlocksReply->abort();
        m_pageBlocksReply = nullptr;
    }
    if (m_tableSummaryReply) {
        m_tableSummaryReply->abort();
        m_tableSummaryReply = nullptr;
    }
    abortPrefetchReplies(this);
    if (m_progressDirty && m_ready)
        saveProgress();
    m_progressTimer.stop();
    m_progressDirty = false;
    m_statsTimer.stop();
    if (m_server->state() == QProcess::NotRunning)
        return;
    m_server->terminate();
    if (!m_server->waitForFinished(1500)) {
        m_server->kill();
        m_server->waitForFinished(500);
    }
}

void Controller::readReadiness() {
    if (m_ready)
        return;
    m_stdout += m_server->readAllStandardOutput();
    const int end = m_stdout.indexOf('\n');
    if (end < 0)
        return;
    const QByteArray line = m_stdout.left(end).trimmed();
    m_stdout.clear();

    // Only the exact loopback address the server bound is accepted, as the
    // launcher requires; anything else is a service we do not talk to.
    static const QRegularExpression address(QStringLiteral("^http://127\\.0\\.0\\.1:([1-9][0-9]{0,4})$"));
    const auto match = address.match(QString::fromUtf8(line));
    const int port = match.hasMatch() ? match.captured(1).toInt() : 0;
    if (port < 1 || port > 65535) {
        fail(tr("El servidor local comunicó una dirección inválida."));
        return;
    }

    m_readyTimeout.stop();
    m_starting = false;
    m_base = QUrl(QString::fromUtf8(line));
    setReady(true);
    m_libraryRefresh.start();
    m_statsTimer.start();
    refreshAccountStatus();
    refreshModels();
    loadSample();
}

void Controller::refreshAccountStatus() {
    if (!m_ready)
        return;
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/config"))));
    request.setTransferTimeout(15000);
    auto *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply] {
        reply->deleteLater();
        if (!m_ready || reply->error() != QNetworkReply::NoError)
            return;
        const QJsonObject config = QJsonDocument::fromJson(reply->readAll()).object();
        if (config.contains(QStringLiteral("playback_speed"))) {
            const double rate = qBound(0.75, config.value(QStringLiteral("playback_speed")).toDouble(1.0), 2.0);
            if (!qFuzzyCompare(rate, m_playbackSpeed)) {
                m_playbackSpeed = rate;
                readerSettings().setValue(QStringLiteral("playbackSpeed"), rate);
                emit playbackSpeedChanged();
            }
        }
        const bool wake = config.value(QStringLiteral("wake")).toBool();
        if (wake != m_wakeAvailable) {
            m_wakeAvailable = wake;
            emit conversationChanged();
            if (!wake && m_conversationEnabled)
                cancelConversation(true);
            else
                refreshConversationStatus();
        }
        const QJsonObject account = config.value(QStringLiteral("chatgpt")).toObject();
        const QString status = account.value(QStringLiteral("connected")).toBool()
            ? tr("Conectado: %1").arg(account.value(QStringLiteral("email")).toString())
            : (account.value(QStringLiteral("available")).toBool()
                   ? tr("Cuenta de ChatGPT no conectada") : tr("Inicio de sesión no disponible"));
        if (status != m_accountStatus) {
            m_accountStatus = status;
            emit accountStatusChanged();
        }
    });
}

void Controller::loadSample() {
    refreshLibrary();
    loadBook(m_bookId);
}

void Controller::refreshLibrary() {
    // One catalog request at a time. The periodic timer and an explicit
    // refresh that overlap share the request already in flight.
    if (!m_ready || m_libraryReply)
        return;
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/books"))));
    request.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(request);
    m_libraryReply = reply;
    connect(reply, &QNetworkReply::finished, this, [this, reply] {
        reply->deleteLater();
        if (m_libraryReply == reply)
            m_libraryReply = nullptr;
        if (!m_ready || reply->error() != QNetworkReply::NoError)
            return;
        const QJsonArray books = QJsonDocument::fromJson(reply->readAll()).array();
        QVariantList loaded;
        for (const QJsonValue &value : books) {
            const QJsonObject book = value.toObject();
            QVariantMap entry{{QStringLiteral("id"), book.value(QStringLiteral("id")).toString()},
                              {QStringLiteral("title"), book.value(QStringLiteral("title")).toString()},
                              {QStringLiteral("kind"), book.value(QStringLiteral("kind")).toString()}};
            if (book.contains(QStringLiteral("pages")))
                entry.insert(QStringLiteral("pages"), book.value(QStringLiteral("pages")).toInt(0));
            if (book.contains(QStringLiteral("position")))
                entry.insert(QStringLiteral("position"), book.value(QStringLiteral("position")).toInt(0));
            if (book.contains(QStringLiteral("percent")))
                entry.insert(QStringLiteral("percent"), book.value(QStringLiteral("percent")).toDouble(0.0));
            const QString rawCover = book.value(QStringLiteral("cover_url")).toString().trimmed();
            if (!rawCover.isEmpty())
                entry.insert(QStringLiteral("cover_url"), m_base.resolved(QUrl(rawCover)).toString());
            loaded.append(entry);
        }
        // Replacing the model only when it changed keeps the current combo
        // selection, the open book and every reader control untouched.
        if (loaded == m_library)
            return;
        m_library = loaded;
        emit libraryChanged();
    });
}

void Controller::openBook(const QString &id) {
    if (id.isEmpty())
        return;
    setCommandFeedback({});
    if (id != m_pendingJumpBook) {
        m_pendingJumpBook.clear();
        m_pendingJumpFragment = -1;
        m_pendingJumpPage = -1;
    }
    if (id == m_bookId)
        return;
    if (m_progressDirty)
        saveProgress();
    cancelConversation(true);
    ++m_revision;
    if (m_speech) {
        m_speech->abort();
        m_speech = nullptr;
    }
    clearAudio();
    resetNarration();
    if (m_highlightReply) {
        QNetworkReply *stale = m_highlightReply;
        m_highlightReply = nullptr;
        stale->abort();
    }
    abortPrefetchReplies(this);
    m_prefetchedPages.clear();
    m_inflightPages.clear();
    clearPageCaches();
    resetTableSummaryState();
    setTableSummaryText({});
    if (m_pageImageCache)
        m_pageImageCache->clear();
    m_jumpStack.clear();
    m_jumpForwardStack.clear();
    emit jumpHistoryChanged();
    if (!m_annotations.isEmpty()) {
        m_annotations.clear();
        emit annotationsChanged();
    }
    if (!m_toc.isEmpty()) {
        m_toc.clear();
        emit tocChanged();
    }
    if (!m_searchAllBooks && !m_searchResults.isEmpty()) {
        m_searchResults.clear();
        emit searchResultsChanged();
    }
    setMode(QStringLiteral("loading"));
    setParts({});
    setHighlight(QStringLiteral("{\"locatable\":false}"));
    setBookId(id);
    loadBook(id);
}

void Controller::openBookAt(const QString &bookId, int fragmentIdx, int targetPage) {
    if (bookId.isEmpty())
        return;
    if (bookId == m_bookId && !m_parts.isEmpty() && m_mode != QStringLiteral("loading")) {
        m_pendingJumpBook.clear();
        m_pendingJumpFragment = -1;
        m_pendingJumpPage = -1;
        if (fragmentIdx >= 0)
            seek(fragmentIdx);
        else if (targetPage > 0)
            goToPage(targetPage);
        return;
    }
    m_pendingJumpBook = bookId;
    m_pendingJumpFragment = fragmentIdx;
    m_pendingJumpPage = targetPage;
    if (bookId != m_bookId)
        openBook(bookId);
}

void Controller::loadBook(const QString &id) {
    const QString path = QStringLiteral("/books/%1").arg(QString::fromLatin1(QUrl::toPercentEncoding(id)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply, id] {
        reply->deleteLater();
        if (!m_ready || id != m_bookId)
            return;
        if (reply->error() != QNetworkReply::NoError) {
            if (m_pendingJumpBook == id) {
                m_pendingJumpBook.clear();
                m_pendingJumpFragment = -1;
                m_pendingJumpPage = -1;
            }
            fail(tr("No se pudo abrir el libro."));
            return;
        }
        const QJsonObject book = QJsonDocument::fromJson(reply->readAll()).object();
        const QJsonArray parts = book.value(QStringLiteral("parts")).toArray();
        if (parts.isEmpty()) {
            if (m_pendingJumpBook == id) {
                m_pendingJumpBook.clear();
                m_pendingJumpFragment = -1;
                m_pendingJumpPage = -1;
            }
            fail(tr("El libro de muestra no tiene texto."));
            return;
        }
        QVariantList loaded;
        for (const QJsonValue &part : parts) {
            const QJsonObject object = part.toObject();
            QString bType = object.value(QStringLiteral("block_type")).toString();
            if (bType.isEmpty())
                bType = object.value(QStringLiteral("blockType")).toString();
            if (bType.isEmpty())
                bType = object.value(QStringLiteral("type")).toString();
            QVariantMap partMap{{QStringLiteral("page"), object.value(QStringLiteral("page")).toInt(1)},
                                {QStringLiteral("text"), object.value(QStringLiteral("text")).toString()}};
            if (!bType.isEmpty())
                partMap.insert(QStringLiteral("block_type"), bType.toLower());
            loaded.append(partMap);
        }
        setBookId(id);
        setTitle(book.value(QStringLiteral("title")).toString());
        setPages(qMax(1, book.value(QStringLiteral("pages")).toInt(1)));
        setParts(loaded);
        int initialPos = qBound(0, book.value(QStringLiteral("position")).toInt(0), loaded.size() - 1);
        if (m_pendingJumpBook == id) {
            const int pendingFragment = m_pendingJumpFragment;
            const int pendingPage = m_pendingJumpPage;
            m_pendingJumpBook.clear();
            m_pendingJumpFragment = -1;
            m_pendingJumpPage = -1;
            if (pendingFragment >= 0) {
                initialPos = qBound(0, pendingFragment, loaded.size() - 1);
            } else if (pendingPage > 0) {
                int best = -1;
                for (int i = 0; i < loaded.size(); ++i) {
                    const int p = loaded.at(i).toMap().value(QStringLiteral("page")).toInt();
                    const int pageNum = p > 0 ? p : 1;
                    if (pageNum == pendingPage) {
                        best = i;
                        break;
                    }
                    if (best < 0 && pageNum > pendingPage)
                        best = i;
                }
                initialPos = best >= 0 ? best : loaded.size() - 1;
            }
        }
        setFormat(book.value(QStringLiteral("kind")).toString());
        setPosition(initialPos);
        setPageImageUrl(pageUrlFor(page()));
        m_pageEnteredEpoch = QDateTime::currentSecsSinceEpoch();
        m_lastStatsPage = page();
        setMode(QStringLiteral("paused"));
        refreshPageBlocks(page());
        if (m_format == QStringLiteral("pdf") && !m_textView)
            fetchVisiblePageWords();
        if (m_format == QStringLiteral("pdf") || m_format == QStringLiteral("epub")) {
            m_narrationBook = id;
            if (book.value(QStringLiteral("narrationSaved")).toBool())
                m_savedVoices.insert(QStringLiteral("local"));
            if (book.value(QStringLiteral("cloudNarrationSaved")).toBool())
                m_savedVoices.insert(QStringLiteral("cloud"));
            m_narrationSaved = m_savedVoices.contains(m_voiceMode);
            m_prepareIndex = m_position;
            emit narrationSaveChanged();
            pumpNarration();
        }
        if (m_format == QStringLiteral("pdf") && !m_textView)
            requestHighlight(page(), m_position);
        refreshAnnotations();
        refreshToc();
    });
}

void Controller::scheduleProgressSave() {
    if (!m_ready || m_parts.isEmpty())
        return;
    m_progressDirty = true;
    m_progressTimer.start();
}

void Controller::setStatsHeartbeatInterval(int milliseconds) {
    m_statsTimer.setInterval(qMax(10, milliseconds));
    if (m_ready && m_statsTimer.isActive())
        m_statsTimer.start();
}

void Controller::sendStatsHeartbeat() {
    if (!m_ready || m_stopping || m_bookId.isEmpty() || m_parts.isEmpty())
        return;
    const qint64 now = QDateTime::currentSecsSinceEpoch();
    if (m_pageEnteredEpoch <= 0)
        m_pageEnteredEpoch = now;
    const qint64 elapsed = qMax<qint64>(0, now - m_pageEnteredEpoch);
    const int curPage = page();
    const int totalPages = qMax(1, m_pages);
    const double percent = qBound(0.0, (double(m_position + 1) / double(m_parts.size())) * 100.0, 100.0);

    QJsonObject bookEntry{
        {QStringLiteral("book_id"), m_bookId},
        {QStringLiteral("title"), m_title},
        {QStringLiteral("pages"), totalPages},
        {QStringLiteral("current_page"), curPage},
        {QStringLiteral("percent_finished"), percent},
        {QStringLiteral("last_open"), now}
    };
    QJsonArray events;
    if (elapsed > 0) {
        events.append(QJsonObject{
            {QStringLiteral("book_id"), m_bookId},
            {QStringLiteral("title"), m_title},
            {QStringLiteral("page"), curPage},
            {QStringLiteral("start_time"), m_pageEnteredEpoch},
            {QStringLiteral("duration"), elapsed}
        });
    }
    QJsonObject payload{
        {QStringLiteral("device_id"), QStringLiteral("pc-qt6")},
        {QStringLiteral("platform"), QStringLiteral("linux-qt6")},
        {QStringLiteral("books"), QJsonArray{bookEntry}},
        {QStringLiteral("page_events"), events}
    };

    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/api/sync/stats"))));
    request.setTransferTimeout(15000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(request, QJsonDocument(payload).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, reply, &QObject::deleteLater);
    m_pageEnteredEpoch = now;
}

void Controller::saveProgress() {
    m_progressTimer.stop();
    if (!m_ready || m_parts.isEmpty())
        return;
    m_progressDirty = false;
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/progress"))));
    request.setTransferTimeout(15000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(request, QJsonDocument(QJsonObject{
        {QStringLiteral("id"), m_bookId}, {QStringLiteral("position"), m_position}
    }).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, reply, &QObject::deleteLater);
}

void Controller::ask(const QString &question) {
    const QString prompt = question.trimmed();
    if (!m_ready || prompt.isEmpty() || prompt.size() > 600 || m_parts.isEmpty())
        return;
    setCommandFeedback({});
    // A written question must not fight the microphone or let its own answer
    // activate conversation mode again.
    if (m_conversationState != QStringLiteral("waiting")
        && m_conversationState != QStringLiteral("off"))
        cancelConversation(true);
    const int revision = ++m_revision;
    if (!m_asking) {
        m_asking = true;
        emit askingChanged();
    }
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/ask"))));
    request.setTransferTimeout(30000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(request, QJsonDocument(QJsonObject{
        {QStringLiteral("id"), m_bookId}, {QStringLiteral("position"), m_position},
        {QStringLiteral("question"), prompt},
        {QStringLiteral("provider"), m_provider},
        {QStringLiteral("model"), m_selectedModel}
    }).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, this, [this, reply, revision] {
        reply->deleteLater();
        if (m_asking && revision == m_revision) {
            m_asking = false;
            emit askingChanged();
        }
        if (revision != m_revision || !m_ready)
            return;
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo responder la pregunta."));
            return;
        }
        const QJsonObject payload = QJsonDocument::fromJson(reply->readAll()).object();
        m_answer = payload.value(QStringLiteral("answer")).toString();
        emit answerChanged();
        const QJsonArray actions = payload.value(QStringLiteral("actions")).toArray();
        const QJsonArray createdAnnotations = payload.value(QStringLiteral("created_annotations")).toArray();
        if (!actions.isEmpty())
            executeActions(actions);
        if (!createdAnnotations.isEmpty())
            refreshAnnotations();
        if (!m_answer.isEmpty()) {
            QNetworkRequest speech(m_base.resolved(QUrl(QStringLiteral("/speak"))));
            speech.setTransferTimeout(m_voiceMode == QStringLiteral("cloud") ? 45000 : 15000);
            speech.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
            speech.setRawHeader("Origin", m_base.toString().toUtf8());
            QNetworkReply *audio = m_network->post(speech, QJsonDocument(QJsonObject{
                {QStringLiteral("text"), m_answer}, {QStringLiteral("voiceMode"), m_voiceMode}
            }).toJson(QJsonDocument::Compact));
            connect(audio, &QNetworkReply::finished, this, [this, audio, revision] {
                audio->deleteLater();
                if (revision != m_revision || !m_ready)
                    return;
                if (audio->error() != QNetworkReply::NoError) {
                    const auto detail = QJsonDocument::fromJson(audio->isOpen() ? audio->readAll() : QByteArray()).object()
                                            .value(QStringLiteral("error")).toString();
                    if (!detail.isEmpty())
                        setError(detail);
                    return;
                }
                const QByteArray wav = audio->readAll();
                if (!wav.startsWith("RIFF") || !writeAudio(wav))
                    return;
                if (!m_hasAudio) {
                    m_hasAudio = true;
                    emit hasAudioChanged();
                }
                setAudioSource(QUrl::fromLocalFile(m_audioPath));
                emit audioRequested(m_audioSource);
            });
        }
    });
}

void Controller::setVoiceMode(const QString &mode) {
    if ((mode != QStringLiteral("local") && mode != QStringLiteral("cloud")) || mode == m_voiceMode)
        return;

    cancelConversation(false);
    if (m_mode == QStringLiteral("reading"))
        setMode(QStringLiteral("paused"));
    resetTableSummaryState();
    ++m_revision;
    m_voiceMode = mode;
    readerSettings().setValue(QStringLiteral("voiceMode"), mode);
    m_prefetched.clear();
    m_prepareIndex = m_position;
    m_prepareStarted = false;
    m_prepareFailed = false;
    m_narrationRetry.stop();
    m_saveIndex = -1;
    ++m_saveGeneration;
    m_narrationSaved = m_savedVoices.contains(mode);
    if (m_speech) {
        auto *pending = m_speech.data();
        m_speech = nullptr;
        pending->abort();
    }
    clearAudio();
    setError({});
    emit voiceModeChanged();
    emit narrationSaveChanged();
}

void Controller::setProvider(const QString &provider) {
    if (!validProvider(provider) || m_provider == provider)
        return;
    auto settings = readerSettings();
    settings.setValue(QStringLiteral("provider"), provider);
    m_provider = provider;
    m_selectedModel = settings.value(modelSetting(provider)).toString();
    m_models.clear();
    emit providerChanged();
    emit modelsChanged();
    refreshModels();
}

void Controller::setSelectedModel(const QString &model) {
    if (m_selectedModel == model || (!model.isEmpty() && !m_models.contains(model)))
        return;
    readerSettings().setValue(modelSetting(m_provider), model);
    m_selectedModel = model;
    emit modelsChanged();
}

void Controller::refreshModels() {
    const int revision = ++m_modelsRevision;
    if (!m_ready || m_provider == QStringLiteral("mock"))
        return;

    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/models/") + m_provider)));
    request.setTransferTimeout(25000);
    auto *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply, revision] {
        reply->deleteLater();
        if (!m_ready || revision != m_modelsRevision)
            return;
        const auto response = QJsonDocument::fromJson(reply->isOpen() ? reply->readAll() : QByteArray());
        if (reply->error() != QNetworkReply::NoError) {
            const QString detail = response.object().value(QStringLiteral("error")).toString();
            setError(detail.isEmpty() ? tr("No se pudieron cargar los modelos.") : detail);
            return;
        }
        QStringList models;
        for (const auto &entry : response.array())
            models.append(entry.toString());
        m_models = models;
        if (!m_models.isEmpty() && !m_selectedModel.isEmpty() && !m_models.contains(m_selectedModel))
            setSelectedModel({});
        else
            emit modelsChanged();
    });
}

void Controller::connectChatGPT() {
    if (!m_ready)
        return;
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/auth/start"))));
    request.setTransferTimeout(30000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    auto *reply = m_network->post(request, QByteArrayLiteral("{}"));
    connect(reply, &QNetworkReply::finished, this, [this, reply] {
        reply->deleteLater();
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo iniciar la conexión con ChatGPT."));
            return;
        }
        const QString url = QJsonDocument::fromJson(reply->readAll()).object()
                                .value(QStringLiteral("url")).toString();
        const QUrl parsed(url);
        if (parsed.scheme() != QStringLiteral("https") || parsed.host() != QStringLiteral("auth.openai.com")) {
            setError(tr("El servicio devolvió una dirección de inicio de sesión inválida."));
            return;
        }
        if (!QDesktopServices::openUrl(parsed))
            setError(tr("No se pudo abrir el navegador del sistema."));
        else
            m_accountStatus = tr("Esperando autorización en el navegador");
        emit accountStatusChanged();
    });
}

void Controller::disconnectChatGPT() {
    if (!m_ready)
        return;
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/auth/logout"))));
    request.setTransferTimeout(30000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    auto *reply = m_network->post(request, QByteArrayLiteral("{}"));
    connect(reply, &QNetworkReply::finished, this, [this, reply] {
        reply->deleteLater();
        if (reply->error() == QNetworkReply::NoError) {
            readerSettings().remove(modelSetting(QStringLiteral("chatgpt")));
            if (m_provider == QStringLiteral("chatgpt")) {
                ++m_modelsRevision;
                m_models.clear();
                m_selectedModel.clear();
                emit modelsChanged();
            }
        }
        refreshAccountStatus();
    });
}

void Controller::toggle() {
    if (m_mode == QStringLiteral("reading"))
        pause();
    else
        play();
}

void Controller::play() {
    if (!m_ready || m_parts.isEmpty() || m_mode == QStringLiteral("reading"))
        return;
    if (m_conversationState == QStringLiteral("question")
        || m_conversationState == QStringLiteral("thinking")
        || m_conversationState == QStringLiteral("answering"))
        cancelConversation(true);
    if (m_mode == QStringLiteral("finished"))
        setPosition(0);
    setError({});
    setPlaying(false);
    m_prepareStarted = true;
    m_prepareFailed = false;
    setMode(QStringLiteral("reading"));
    ++m_revision;
    requestNarration();
}

void Controller::pause() {
    if (m_conversationState == QStringLiteral("question")
        || m_conversationState == QStringLiteral("thinking")
        || m_conversationState == QStringLiteral("answering")
        || m_conversationReturnPending) {
        cancelConversation(true);
        return;
    }
    if (m_mode != QStringLiteral("reading"))
        return;
    setMode(QStringLiteral("paused"));
    resetTableSummaryState();
    // A reply still on its way belongs to the reading that just ended.
    ++m_revision;
    if (m_speech) {
        m_speech->abort();
        m_speech = nullptr;
    }
    clearAudio();
}

void Controller::seek(int position) {
    if (m_parts.isEmpty())
        return;
    const int target = qBound(0, position, m_parts.size() - 1);
    if (target == m_position && m_mode != QStringLiteral("finished"))
        return;
    if (m_conversationState != QStringLiteral("waiting")
        && m_conversationState != QStringLiteral("off"))
        cancelConversation(true);
    const bool reading = m_mode == QStringLiteral("reading");
    resetTableSummaryState();
    m_lastSummarizedTablePos = -1;
    setPosition(target);
    m_prepareIndex = target;
    ++m_revision;
    if (m_speech) {
        m_speech->abort();
        m_speech = nullptr;
    }
    clearAudio();
    setMode(reading ? QStringLiteral("reading") : QStringLiteral("paused"));
    if (reading)
        requestNarration();
    else
        pumpNarration();
}

void Controller::nextPart() {
    seek(m_position + 1);
}

void Controller::previousPart() {
    seek(m_position - 1);
}

void Controller::requestNarration() {
    const int revision = m_revision;
    const QString spoken = text();
    if (spoken.isEmpty())
        return;

    if (m_mode == QStringLiteral("reading")
        && blockType() == QStringLiteral("table")
        && m_lastSummarizedTablePos != m_position) {
        startTableSummary(m_position);
        return;
    }

    requestSpeakText(spoken, revision);
}

void Controller::requestSpeakText(const QString &spoken, int revision) {
    if (spoken.isEmpty())
        return;

    if (m_speech)
        m_speech->abort();
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/speak"))));
    request.setTransferTimeout(m_voiceMode == QStringLiteral("local") ? 15000 : 60000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    const QJsonObject payload{{QStringLiteral("id"), m_bookId},
                              {QStringLiteral("position"), m_position},
                              {QStringLiteral("voiceMode"), m_voiceMode},
                              {QStringLiteral("text"), spoken}};
    QNetworkReply *reply = m_network->post(request, QJsonDocument(payload).toJson(QJsonDocument::Compact));
    m_speech = reply;
    connect(reply, &QNetworkReply::finished, this, [this, reply, revision] {
        reply->deleteLater();
        if (m_speech == reply)
            m_speech = nullptr;
        QTimer::singleShot(0, this, &Controller::pumpNarration);
        // Cancelled, stale, or no longer reading: the answer belongs to a
        // narration the window has already left behind.
        if (revision != m_revision || m_mode != QStringLiteral("reading"))
            return;
        const QByteArray wav = reply->isOpen() ? reply->readAll() : QByteArray();
        QString error;
        if (reply->error() != QNetworkReply::NoError) {
            error = QJsonDocument::fromJson(wav).object().value(QStringLiteral("error")).toString();
            if (error.isEmpty())
                error = tr("No se pudo generar la voz. Volvé a pulsar reproducir para reintentar.");
            m_prepareFailed = true;
        }
        else if (!wav.startsWith("RIFF"))
            error = tr("El servicio local no devolvió audio.");
        else if (!writeAudio(wav))
            error = tr("No se pudo preparar el audio.");
        if (!error.isEmpty()) {
            audioFailed();
            setError(error);
            return;
        }
        if (!m_hasAudio) {
            m_hasAudio = true;
            emit hasAudioChanged();
        }
        setAudioSource(QUrl::fromLocalFile(m_audioPath));
        emit audioRequested(m_audioSource);
    });
}

void Controller::startTableSummary(int position) {
    resetTableSummaryState();
    m_lastSummarizedTablePos = position;
    m_tableSummaryPhase = TableSummaryPhase::Intro;
    m_tableSummaryPosition = position;
    m_tableSummaryReady = false;
    m_pendingTableSummary.clear();
    setTableSummaryText(tr("El agente le resumirá la tabla…"));

    const int revision = m_revision;
    const QString book = m_bookId;
    const QString path = QStringLiteral("/books/%1/table-summary")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(book)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(30000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    const QJsonObject payload{{QStringLiteral("id"), book},
                              {QStringLiteral("fragment_idx"), position},
                              {QStringLiteral("position"), position},
                              {QStringLiteral("page"), page()},
                              {QStringLiteral("text"), text()},
                              {QStringLiteral("provider"), m_provider},
                              {QStringLiteral("model"), m_selectedModel}};
    QNetworkReply *reply = m_network->post(request, QJsonDocument(payload).toJson(QJsonDocument::Compact));
    m_tableSummaryReply = reply;
    connect(reply, &QNetworkReply::finished, this, [this, reply, revision, book, position] {
        reply->deleteLater();
        if (m_tableSummaryReply == reply)
            m_tableSummaryReply = nullptr;
        if (revision != m_revision || book != m_bookId || position != m_tableSummaryPosition
            || m_mode != QStringLiteral("reading"))
            return;
        const QByteArray body = reply->isOpen() ? reply->readAll() : QByteArray();
        const QString summary = QJsonDocument::fromJson(body).object()
                                    .value(QStringLiteral("summary")).toString().trimmed();
        if (reply->error() != QNetworkReply::NoError || summary.isEmpty()) {
            const bool waiting = (m_tableSummaryPhase == TableSummaryPhase::WaitingForSummary);
            setTableSummaryText({});
            if (waiting) {
                resetTableSummaryState();
                requestSpeakText(text(), m_revision);
            } else {
                // Keep Intro phase active so audioFinished() falls back to reading
                // the raw table fragment after the intro finishes.
                m_pendingTableSummary.clear();
                m_tableSummaryReady = false;
            }
            return;
        }
        m_pendingTableSummary = summary;
        m_tableSummaryReady = true;
        setTableSummaryText(summary);
        if (m_tableSummaryPhase == TableSummaryPhase::WaitingForSummary)
            speakPendingTableSummary(m_revision);
    });

    requestSpeakText(tr("El agente le resumirá la tabla."), revision);
}

void Controller::speakPendingTableSummary(int revision) {
    if (!m_tableSummaryReady || m_pendingTableSummary.isEmpty())
        return;
    const QString summary = m_pendingTableSummary;
    m_tableSummaryPhase = TableSummaryPhase::SpeakingSummary;
    requestSpeakText(summary, revision);
}

void Controller::setTableSummaryText(const QString &text) {
    if (m_tableSummaryText == text)
        return;
    m_tableSummaryText = text;
    emit tableSummaryTextChanged();
}

void Controller::resetTableSummaryState() {
    if (m_tableSummaryReply) {
        QNetworkReply *stale = m_tableSummaryReply;
        m_tableSummaryReply = nullptr;
        stale->abort();
    }
    m_tableSummaryPhase = TableSummaryPhase::None;
    m_tableSummaryReady = false;
    m_pendingTableSummary.clear();
    m_tableSummaryPosition = -1;
}

QNetworkReply *Controller::postNarration(const QString &path, int index, const QString &mode) {
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(mode.isEmpty() && m_voiceMode == QStringLiteral("local") ? 15000 : 60000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QJsonObject payload{{QStringLiteral("id"), m_bookId}, {QStringLiteral("position"), index},
                        {QStringLiteral("voiceMode"), m_voiceMode}};
    if (mode.isEmpty())
        payload.insert(QStringLiteral("text"), text());
    else
        payload.insert(QStringLiteral("mode"), mode);
    return m_network->post(request, QJsonDocument(payload).toJson(QJsonDocument::Compact));
}

void Controller::resetNarration() {
    m_narrationBook.clear();
    m_prefetched.clear();
    m_savedVoices.clear();
    m_prepareIndex = 0;
    m_prepareFailed = false;
    m_prepareStarted = false;
    m_narrationRetry.stop();
    m_saveIndex = -1;
    ++m_saveGeneration;
    m_narrationSaved = false;
    emit narrationSaveChanged();
}

void Controller::toggleSaveNarration() {
    if (!m_ready || m_narrationBook.isEmpty() || m_narrationSaved)
        return;
    ++m_saveGeneration;
    m_saveIndex = savingNarration() ? -1 : 0;
    emit narrationSaveChanged();
    pumpNarration();
}

void Controller::pumpNarration() {
    if (!m_ready || m_narrationBook.isEmpty() || m_backgroundNarration || m_speech
        || m_narrationRetry.isActive() || m_narrationSaved)
        return;

    const bool saving = savingNarration();
    if (!saving) {
        if (m_prepareFailed || (!m_prepareStarted && m_voiceMode == QStringLiteral("cloud")))
            return;
        while (m_prepareIndex < size() && m_prefetched.contains(m_prepareIndex))
            ++m_prepareIndex;
        if (m_prepareIndex >= size())
            return;
    }

    const int index = saving ? m_saveIndex : m_prepareIndex;
    const QString book = m_narrationBook;
    const QString voice = m_voiceMode;
    const int generation = m_saveGeneration;
    auto *reply = postNarration(QStringLiteral("/narration"), index,
                                saving ? QStringLiteral("save") : QStringLiteral("prepare"));
    m_backgroundNarration = reply;
    connect(reply, &QNetworkReply::finished, this, [this, reply, book, voice, index, saving, generation] {
        reply->deleteLater();
        m_backgroundNarration = nullptr;
        if (m_ready && book == m_narrationBook && voice == m_voiceMode && generation == m_saveGeneration) {
            const int status = reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt();
            if (status == 409) {
                m_narrationRetry.start();
            } else if (!saving) {
                if (reply->error() == QNetworkReply::NoError)
                    m_prefetched.insert(index);
                else {
                    m_prepareFailed = true;
                    if (voice == QStringLiteral("cloud") && m_mode == QStringLiteral("reading")) {
                        const auto detail = QJsonDocument::fromJson(reply->isOpen() ? reply->readAll() : QByteArray()).object()
                                                .value(QStringLiteral("error")).toString();
                        setError(detail.isEmpty() ? tr("No se pudo preparar la voz online.") : detail);
                    }
                }
            } else if (reply->error() != QNetworkReply::NoError) {
                m_saveIndex = -1;
                const auto detail = QJsonDocument::fromJson(reply->isOpen() ? reply->readAll() : QByteArray()).object()
                                        .value(QStringLiteral("error")).toString();
                setError(detail.isEmpty() ? tr("No se pudo guardar la narración.") : detail);
                emit narrationSaveChanged();
            } else {
                ++m_saveIndex;
                if (m_saveIndex == size()) {
                    m_saveIndex = -1;
                    m_narrationSaved = true;
                    m_savedVoices.insert(m_voiceMode);
                }
                emit narrationSaveChanged();
            }
        }
        pumpNarration();
    });
}

bool Controller::writeAudio(const QByteArray &wav) {
    if (!m_audioDirectory.isValid())
        return false;
    const QString path = m_audioDirectory.filePath(QStringLiteral("speech-%1.wav").arg(m_revision));
    QFile file(path);
    if (!file.open(QIODevice::WriteOnly) || file.write(wav) != wav.size())
        return false;
    file.close();
    if (!m_audioPath.isEmpty() && m_audioPath != path)
        QFile::remove(m_audioPath);
    m_audioPath = path;
    return true;
}

void Controller::clearAudio() {
    setAudioSource(QUrl());
    setPlaying(false);
    if (!m_audioPath.isEmpty()) {
        QFile::remove(m_audioPath);
        m_audioPath.clear();
    }
}

void Controller::audioStarted() {
    if (m_conversationState == QStringLiteral("answering")) {
        if (!m_playing) {
            setPlaying(true);
            emit playbackStarted();
        }
        return;
    }
    if (m_mode != QStringLiteral("reading") || m_playing)
        return;
    setPlaying(true);
    emit playbackStarted();
}

void Controller::audioFinished() {
    setPlaying(false);
    if (m_conversationState == QStringLiteral("answering")) {
        finishVoiceAnswer();
        return;
    }
    if (m_mode != QStringLiteral("reading"))
        return;
    ++m_revision;
    clearAudio();
    if (m_tableSummaryPhase == TableSummaryPhase::Intro) {
        if (m_tableSummaryReady && !m_pendingTableSummary.isEmpty()) {
            speakPendingTableSummary(m_revision);
            return;
        }
        if (m_tableSummaryReply) {
            m_tableSummaryPhase = TableSummaryPhase::WaitingForSummary;
            return;
        }
        // Summary already failed during intro: fall back to reading the table fragment normally.
        resetTableSummaryState();
        setTableSummaryText({});
        requestSpeakText(text(), m_revision);
        return;
    }
    if (m_tableSummaryPhase == TableSummaryPhase::SpeakingSummary) {
        resetTableSummaryState();
    }
    if (m_position + 1 < m_parts.size()) {
        setPosition(m_position + 1);
        requestNarration();
    } else {
        setMode(QStringLiteral("finished"));
    }
}

void Controller::audioFailed() {
    if (m_conversationState == QStringLiteral("answering")) {
        ++m_revision;
        clearAudio();
        setMode(QStringLiteral("paused"));
        setError(tr("No se pudo reproducir la respuesta de voz."));
        cancelConversation(true);
        return;
    }
    if (m_mode != QStringLiteral("reading"))
        return;
    setMode(QStringLiteral("paused"));
    resetTableSummaryState();
    ++m_revision;
    clearAudio();
    setError(tr("No se pudo reproducir la voz."));
}

void Controller::toggleConversation() {
    setConversationEnabled(!m_conversationEnabled);
}

void Controller::setConversationEnabled(bool enabled) {
    if (enabled == m_conversationEnabled) {
        refreshConversationStatus();
        return;
    }
    if (!enabled) {
        const bool answering = m_conversationState == QStringLiteral("answering");
        cancelConversation(false);
        if (answering) {
            ++m_revision;
            clearAudio();
        }
        return;
    }
    if (!m_ready) {
        setConversationStatus(tr("El servicio local todavía no está listo."));
        return;
    }
    if (!m_wakeAvailable) {
        setError(tr("Falta el modelo local de voz. Ejecutá ./setup.sh --voz e intentá de nuevo."));
        setConversationStatus(tr("Conversación por voz no disponible: falta el modelo local."));
        return;
    }
    if (!m_voiceInput || !m_voiceInput->available()) {
        setError(tr("No hay un micrófono compatible disponible."));
        setConversationStatus(tr("Conversación por voz no disponible: no hay micrófono."));
        return;
    }
    m_conversationEnabled = true;
    setConversationState(m_mode == QStringLiteral("reading") ? QStringLiteral("listening")
                                                            : QStringLiteral("waiting"));
    if (m_mode == QStringLiteral("reading"))
        beginConversationListening();
    else
        refreshConversationStatus();
    emit conversationChanged();
}

void Controller::setConversationState(const QString &state) {
    if (m_conversationState == state)
        return;
    m_conversationState = state;
    emit conversationChanged();
}

void Controller::setConversationStatus(const QString &status) {
    if (m_conversationStatus == status)
        return;
    m_conversationStatus = status;
    emit conversationChanged();
}

void Controller::refreshConversationStatus() {
    if (!m_conversationEnabled) {
        setConversationStatus({});
        return;
    }
    if (!m_ready) {
        setConversationStatus(tr("El servicio local todavía no está listo."));
        return;
    }
    if (!m_wakeAvailable) {
        setConversationStatus(tr("Falta el modelo local de voz (./setup.sh --voz)."));
        return;
    }
    if (!m_voiceInput || !m_voiceInput->available()) {
        setConversationStatus(tr("No hay un micrófono compatible disponible."));
        return;
    }
    if (m_conversationState == QStringLiteral("listening")) {
        setConversationStatus(tr("Escuchando «ey lux» o «esperá»…"));
    } else if (m_conversationState == QStringLiteral("question")) {
        setConversationStatus(tr("Te escucho. Preguntá…"));
    } else if (m_conversationState == QStringLiteral("thinking")) {
        setConversationStatus(tr("Entendiendo la pregunta…"));
    } else if (m_conversationState == QStringLiteral("answering")) {
        setConversationStatus(tr("Respondiendo…"));
    } else if (m_mode == QStringLiteral("finished")) {
        setConversationStatus(tr("La lectura terminó. La conversación queda lista."));
    } else {
        setConversationStatus(tr("Conversación activada. Reproducí para escuchar «ey lux» o «esperá»."));
    }
}

void Controller::syncConversationWithMode() {
    if (!m_conversationEnabled)
        return;
    if (m_mode == QStringLiteral("reading")) {
        if (m_conversationState == QStringLiteral("waiting")
            || m_conversationState == QStringLiteral("off"))
            beginConversationListening();
    } else if (m_conversationState == QStringLiteral("listening")) {
        endConversationListening();
    } else if (m_conversationState == QStringLiteral("waiting")
               || m_conversationState == QStringLiteral("off")) {
        refreshConversationStatus();
    }
}

void Controller::beginConversationListening() {
    if (!m_conversationEnabled || !m_ready || m_mode != QStringLiteral("reading"))
        return;
    if (m_conversationState == QStringLiteral("listening") && m_voiceInput && m_voiceInput->running())
        return;
    if (!m_wakeAvailable || !m_voiceInput || !m_voiceInput->available()) {
        setConversationState(QStringLiteral("waiting"));
        refreshConversationStatus();
        return;
    }

    cancelWakeRequest();
    m_wakeBuffer.clear();
    m_wakeQueue.clear();
    m_questionPcm.clear();
    m_questionElapsedMs = 0;
    m_questionSilenceMs = 0;
    m_questionHeardSpeech = false;
    m_questionLimit.stop();
    m_wakeSession = QString::fromLatin1(QUuid::createUuid().toRfc4122().toHex());
    ++m_conversationEpoch;

    if (!m_voiceInput->start()) {
        m_voiceInput->stop();
        stopWakeSession();
        setError(tr("No se pudo iniciar el micrófono para la conversación por voz."));
        m_conversationEnabled = false;
        setConversationState(QStringLiteral("off"));
        setConversationStatus(tr("No se pudo iniciar el micrófono."));
        return;
    }
    setConversationState(QStringLiteral("listening"));
    refreshConversationStatus();
}

void Controller::endConversationListening() {
    ++m_conversationEpoch;
    m_questionLimit.stop();
    cancelWakeRequest();
    m_wakeBuffer.clear();
    m_wakeQueue.clear();
    if (m_voiceInput)
        m_voiceInput->stop();
    stopWakeSession();
    if (m_conversationState == QStringLiteral("listening"))
        setConversationState(QStringLiteral("waiting"));
    refreshConversationStatus();
}

void Controller::cancelConversation(bool keepEnabled) {
    ++m_conversationEpoch;
    m_questionLimit.stop();
    cancelWakeRequest();
    m_wakeBuffer.clear();
    m_wakeQueue.clear();
    m_questionPcm.clear();
    m_questionElapsedMs = 0;
    m_questionSilenceMs = 0;
    m_questionHeardSpeech = false;
    if (m_voiceInput)
        m_voiceInput->stop();
    stopWakeSession();
    m_conversationReturnPending = false;
    m_conversationBook.clear();
    m_conversationPosition = 0;
    if (!keepEnabled) {
        m_conversationEnabled = false;
        setConversationState(QStringLiteral("off"));
        setConversationStatus({});
    } else {
        setConversationState(QStringLiteral("waiting"));
        refreshConversationStatus();
    }
}

void Controller::cancelWakeRequest() {
    if (!m_wakeReply)
        return;
    QNetworkReply *reply = m_wakeReply;
    m_wakeReply = nullptr;
    disconnect(reply, nullptr, this, nullptr);
    reply->abort();
    reply->deleteLater();
}

void Controller::stopWakeSession() {
    if (m_wakeSession.isEmpty())
        return;
    const QString session = m_wakeSession;
    m_wakeSession.clear();
    if (!m_ready || m_base.isEmpty())
        return;
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/wake/stop"))));
    request.setTransferTimeout(3000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(request, QJsonDocument(QJsonObject{
        {QStringLiteral("session"), session}
    }).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, reply, &QNetworkReply::deleteLater);
}

void Controller::onVoiceChunk(const QByteArray &pcm) {
    if (!m_conversationEnabled || pcm.isEmpty())
        return;
    if (m_conversationState == QStringLiteral("listening")) {
        m_wakeBuffer += pcm;
        while (m_wakeBuffer.size() >= wakeChunkBytes) {
            m_wakeQueue.append(m_wakeBuffer.left(wakeChunkBytes));
            m_wakeBuffer.remove(0, wakeChunkBytes);
        }
        while (m_wakeQueue.size() > wakeQueueLimit)
            m_wakeQueue.removeFirst();
        pumpWake();
    } else if (m_conversationState == QStringLiteral("question")) {
        handleQuestionChunk(pcm);
    }
}

void Controller::onVoiceInputError(const QString &message) {
    const bool interrupted = m_conversationReturnPending
        || m_conversationState == QStringLiteral("question")
        || m_conversationState == QStringLiteral("thinking")
        || m_conversationState == QStringLiteral("answering");
    if (interrupted) {
        ++m_revision;
        if (m_speech) {
            m_speech->abort();
            m_speech = nullptr;
        }
        clearAudio();
        setMode(QStringLiteral("paused"));
    }
    cancelConversation(false);
    setError(message.isEmpty() ? tr("Se desconectó el micrófono durante la conversación.") : message);
}

void Controller::pumpWake() {
    if (m_wakeReply || m_wakeQueue.isEmpty() || !m_ready || m_wakeSession.isEmpty()
        || m_conversationState != QStringLiteral("listening"))
        return;
    const int epoch = m_conversationEpoch;
    const QByteArray chunk = m_wakeQueue.takeFirst();
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/wake"))));
    request.setTransferTimeout(5000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/octet-stream"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    request.setRawHeader("X-Wake-Session", m_wakeSession.toUtf8());
    QNetworkReply *reply = m_network->post(request, chunk);
    m_wakeReply = reply;
    connect(reply, &QNetworkReply::finished, this, [this, reply, epoch] {
        reply->deleteLater();
        if (m_wakeReply == reply)
            m_wakeReply = nullptr;
        if (!m_ready || epoch != m_conversationEpoch
            || m_conversationState != QStringLiteral("listening")) {
            pumpWake();
            return;
        }
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo escuchar la palabra de activación."));
            endConversationListening();
            return;
        }
        const bool wake = QJsonDocument::fromJson(reply->readAll()).object()
                              .value(QStringLiteral("wake")).toBool();
        if (wake)
            beginVoiceQuestion();
        else
            pumpWake();
    });
}

void Controller::beginVoiceQuestion() {
    if (m_conversationState != QStringLiteral("listening")
        || !m_conversationEnabled || m_mode != QStringLiteral("reading")) {
        endConversationListening();
        return;
    }
    m_conversationBook = m_bookId;
    m_conversationPosition = m_position;
    m_conversationReturnPending = true;
    ++m_conversationEpoch;
    cancelWakeRequest();
    m_wakeBuffer.clear();
    m_wakeQueue.clear();
    stopWakeSession();
    m_questionPcm.clear();
    m_questionElapsedMs = 0;
    m_questionSilenceMs = 0;
    m_questionHeardSpeech = false;

    ++m_revision;
    if (m_speech) {
        m_speech->abort();
        m_speech = nullptr;
    }
    clearAudio();
    setError({});
    setConversationState(QStringLiteral("question"));
    setMode(QStringLiteral("paused"));
    refreshConversationStatus();
    m_questionLimit.start(questionMaximumMs + 1000);
}

void Controller::handleQuestionChunk(const QByteArray &pcm) {
    if (m_conversationState != QStringLiteral("question") || pcm.isEmpty())
        return;
    m_questionPcm += pcm;
    m_questionElapsedMs += durationMs(pcm.size());
    if (averageLevel(pcm) >= questionLevel) {
        m_questionHeardSpeech = true;
        m_questionSilenceMs = 0;
        setConversationStatus(tr("Escuchando la pregunta…"));
    } else if (m_questionHeardSpeech) {
        m_questionSilenceMs += durationMs(pcm.size());
    }

    if (m_questionHeardSpeech && m_questionSilenceMs >= questionSilenceMs) {
        endVoiceQuestion();
        return;
    }
    if (!m_questionHeardSpeech && m_questionElapsedMs >= questionNoSpeechMs) {
        m_questionPcm.clear();
        endConversationListening();
        resumeAfterConversation();
        return;
    }
    if (m_questionElapsedMs >= questionMaximumMs)
        endVoiceQuestion();
}

void Controller::endVoiceQuestion() {
    if (m_conversationState != QStringLiteral("question"))
        return;
    m_questionLimit.stop();
    if (m_voiceInput)
        m_voiceInput->stop();
    ++m_conversationEpoch;
    const int epoch = m_conversationEpoch;
    const QByteArray pcm = m_questionPcm;
    m_questionPcm.clear();
    m_questionElapsedMs = 0;
    m_questionSilenceMs = 0;
    m_questionHeardSpeech = false;
    m_wakeBuffer.clear();
    m_wakeQueue.clear();
    stopWakeSession();
    if (pcm.isEmpty()) {
        setError(tr("No se escuchó una pregunta."));
        cancelConversation(true);
        return;
    }
    setConversationState(QStringLiteral("thinking"));
    refreshConversationStatus();
    requestQuestionTranscription(pcm, epoch);
}

void Controller::requestQuestionTranscription(const QByteArray &pcm, int epoch) {
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/transcribe/pcm"))));
    request.setTransferTimeout(30000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/octet-stream"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(request, pcm);
    connect(reply, &QNetworkReply::finished, this, [this, reply, epoch] {
        reply->deleteLater();
        if (!m_ready || epoch != m_conversationEpoch
            || m_conversationState != QStringLiteral("thinking"))
            return;
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo entender la pregunta."));
            cancelConversation(true);
            return;
        }
        const QString question = QJsonDocument::fromJson(reply->readAll()).object()
                                     .value(QStringLiteral("text")).toString().trimmed();
        if (question.isEmpty()) {
            setError(tr("No se entendió la pregunta."));
            cancelConversation(true);
            return;
        }
        askByVoice(question, epoch);
    });
}

void Controller::askByVoice(const QString &question, int epoch) {
    if (!m_ready || epoch != m_conversationEpoch
        || m_conversationState != QStringLiteral("thinking"))
        return;
    const int revision = ++m_revision;
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/ask"))));
    request.setTransferTimeout(30000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(request, QJsonDocument(QJsonObject{
        {QStringLiteral("id"), m_conversationBook},
        {QStringLiteral("position"), m_conversationPosition},
        {QStringLiteral("question"), question},
        {QStringLiteral("provider"), m_provider},
        {QStringLiteral("model"), m_selectedModel}
    }).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, this, [this, reply, epoch, revision] {
        reply->deleteLater();
        if (!m_ready || epoch != m_conversationEpoch || revision != m_revision
            || m_conversationState != QStringLiteral("thinking"))
            return;
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo responder la pregunta por voz."));
            cancelConversation(true);
            return;
        }
        const QJsonObject payload = QJsonDocument::fromJson(reply->readAll()).object();
        const QString answer = payload.value(QStringLiteral("answer")).toString();
        const QJsonArray actions = payload.value(QStringLiteral("actions")).toArray();
        const QJsonArray createdAnnotations = payload.value(QStringLiteral("created_annotations")).toArray();
        if (!actions.isEmpty())
            executeActions(actions);
        if (!createdAnnotations.isEmpty())
            refreshAnnotations();
        if (answer.isEmpty()) {
            setError(tr("La respuesta de voz quedó vacía."));
            cancelConversation(true);
            return;
        }
        m_answer = answer;
        emit answerChanged();

        setConversationState(QStringLiteral("answering"));
        refreshConversationStatus();
        QNetworkRequest speech(m_base.resolved(QUrl(QStringLiteral("/speak"))));
        speech.setTransferTimeout(m_voiceMode == QStringLiteral("cloud") ? 45000 : 15000);
        speech.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
        speech.setRawHeader("Origin", m_base.toString().toUtf8());
        QNetworkReply *audio = m_network->post(speech, QJsonDocument(QJsonObject{
            {QStringLiteral("text"), answer}, {QStringLiteral("voiceMode"), m_voiceMode}
        }).toJson(QJsonDocument::Compact));
        connect(audio, &QNetworkReply::finished, this, [this, audio, epoch, revision] {
            audio->deleteLater();
            if (!m_ready || epoch != m_conversationEpoch || revision != m_revision
                || m_conversationState != QStringLiteral("answering"))
                return;
            const QByteArray wav = audio->isOpen() ? audio->readAll() : QByteArray();
            if (audio->error() != QNetworkReply::NoError || !wav.startsWith("RIFF")
                || !writeAudio(wav)) {
                setError(tr("No se pudo generar la respuesta de voz."));
                cancelConversation(true);
                return;
            }
            if (!m_hasAudio) {
                m_hasAudio = true;
                emit hasAudioChanged();
            }
            setAudioSource(QUrl::fromLocalFile(m_audioPath));
            emit audioRequested(m_audioSource);
        });
    });
}

void Controller::finishVoiceAnswer() {
    if (m_conversationState != QStringLiteral("answering"))
        return;
    ++m_revision;
    clearAudio();
    resumeAfterConversation();
}

void Controller::resumeAfterConversation() {
    if (!m_conversationReturnPending) {
        refreshConversationStatus();
        return;
    }
    const bool valid = m_conversationEnabled && m_ready
        && m_mode == QStringLiteral("paused") && m_bookId == m_conversationBook
        && m_error.isEmpty();
    m_conversationReturnPending = false;
    if (!valid) {
        setConversationState(m_conversationEnabled ? QStringLiteral("waiting")
                                                   : QStringLiteral("off"));
        refreshConversationStatus();
        return;
    }
    const int position = m_conversationPosition;
    setConversationState(QStringLiteral("waiting"));
    ++m_revision;
    setError({});
    if (position != m_position)
        setPosition(position);
    setMode(QStringLiteral("reading"));
    requestNarration();
}

void Controller::fail(const QString &message) {
    cancelConversation(false);
    setError(message);
    setMode(QStringLiteral("error"));
    setReady(false);
    m_starting = false;
    ++m_revision;
    if (m_speech) {
        m_speech->abort();
        m_speech = nullptr;
    }
    clearAudio();
    stopServer();
}

void Controller::setMode(const QString &mode) {
    if (m_mode == mode)
        return;
    m_mode = mode;
    emit modeChanged();
    syncConversationWithMode();
}

void Controller::setTitle(const QString &title) {
    if (m_title == title)
        return;
    m_title = title;
    emit titleChanged();
}

void Controller::setParts(const QVariantList &parts) {
    m_parts = parts;
    clearPageCaches();
    emit sizeChanged();
    emit textChanged();
    emit pageChanged();
    rebuildPageTextAndRange();
}

void Controller::setPosition(int position) {
    if (m_position == position)
        return;
    const int oldPage = page();
    m_position = position;
    const int newPage = page();
    emit positionChanged();
    emit textChanged();
    emit pageChanged();
    setPageImageUrl(pageUrlFor(newPage));
    if (newPage != oldPage || m_pageBlocksPage != newPage)
        refreshPageBlocks(newPage);
    else
        rebuildPageTextAndRange();
    if (newPage != m_lastStatsPage) {
        m_pageEnteredEpoch = QDateTime::currentSecsSinceEpoch();
        m_lastStatsPage = newPage;
    }
    scheduleProgressSave();
    if (m_format == QStringLiteral("pdf") && !m_textView && !m_parts.isEmpty()) {
        requestHighlight(newPage, m_position);
        fetchVisiblePageWords();
    }
}

void Controller::setPages(int pages) {
    if (m_pages == pages)
        return;
    m_pages = pages;
    emit pagesChanged();
}

void Controller::setError(const QString &error) {
    if (m_error == error)
        return;
    m_error = error;
    emit errorChanged();
}

void Controller::setReady(bool ready) {
    if (m_ready == ready)
        return;
    m_ready = ready;
    emit readyChanged();
    emit conversationChanged();
}

void Controller::setPlaying(bool playing) {
    if (m_playing == playing)
        return;
    m_playing = playing;
    emit playingChanged();
}

void Controller::setAudioSource(const QUrl &source) {
    if (m_audioSource == source)
        return;
    m_audioSource = source;
    emit audioSourceChanged();
}

void Controller::setTextView(bool textView) {
    if (m_textView == textView)
        return;
    m_textView = textView;
    emit textViewChanged();
    if (m_format == QStringLiteral("pdf") && !m_parts.isEmpty()) {
        if (textView) {
            setHighlight(QStringLiteral("{\"locatable\":false}"));
            refreshPageBlocks(page());
        } else {
            requestHighlight(page(), m_position);
            fetchVisiblePageWords();
        }
    }
}

void Controller::setFormat(const QString &format) {
    if (m_format == format)
        return;
    m_format = format;
    emit formatChanged();
}

void Controller::setPageImageUrl(const QUrl &url) {
    if (m_pageImageUrl == url)
        return;
    m_pageImageUrl = url;
    emit pageImageUrlChanged();
    if (m_format == QStringLiteral("pdf") && m_ready && !m_bookId.isEmpty())
        prefetchAdjacentPages(page());
}

QString Controller::cacheKeyFor(int pageNum) const {
    return QStringLiteral("%1/%2/%3/%4")
        .arg(m_bookId).arg(pageNum).arg(m_einkMode ? 1 : 0).arg(m_autocrop ? 1 : 0);
}

QUrl Controller::pageImageUrlFor(int pageNum) const {
    if (pageNum < 1 || m_bookId.isEmpty())
        return {};
    if (m_imageProviderRegistered && m_format == QStringLiteral("pdf")) {
        const QString cacheKey = cacheKeyFor(pageNum);
        if (m_pageImageCache && m_pageImageCache->contains(cacheKey))
            return QUrl(QStringLiteral("image://lumbrepage/") + cacheKey);
    }
    return pageUrlFor(pageNum);
}

QUrl Controller::fastPageImageUrl() const {
    if (m_format == QStringLiteral("pdf") && !m_bookId.isEmpty())
        return pageImageUrlFor(page());
    return m_pageImageUrl;
}

void Controller::clearError() {
    setError({});
}

void Controller::clearAnswer() {
    if (m_answer.isEmpty())
        return;
    m_answer.clear();
    emit answerChanged();
}

void Controller::nextPage() {
    const int cur = page();
    if (cur >= m_pages)
        return;
    if (m_spreadMode && m_format == QStringLiteral("pdf") && !m_textView) {
        if (cur <= 1) {
            goToPage(2);
            return;
        }
        const int spreadLeft = (cur % 2 == 0) ? cur : cur - 1;
        const int target = spreadLeft + 2;
        if (target <= m_pages)
            goToPage(target);
        return;
    }
    goToPage(cur + 1);
}

void Controller::previousPage() {
    const int cur = page();
    if (cur <= 1)
        return;
    if (m_spreadMode && m_format == QStringLiteral("pdf") && !m_textView) {
        const int spreadLeft = (cur % 2 == 0) ? cur : cur - 1;
        const int target = (spreadLeft <= 2) ? 1 : spreadLeft - 2;
        goToPage(target);
        return;
    }
    goToPage(cur - 1);
}

void Controller::setSpreadMode(bool enabled) {
    if (m_spreadMode == enabled)
        return;
    m_spreadMode = enabled;
    readerSettings().setValue(QStringLiteral("spreadMode"), m_spreadMode);
    emit spreadModeChanged();
    if (m_spreadMode && m_ready && m_format == QStringLiteral("pdf") && !m_bookId.isEmpty()) {
        prefetchAdjacentPages(page());
        fetchVisiblePageWords();
    }
}

QUrl Controller::pageUrlFor(int pageNum) const {
    QUrl url = m_base.resolved(QUrl(QStringLiteral("/books/%1/page/%2")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(m_bookId)))
        .arg(pageNum)));
    QUrlQuery query;
    if (m_einkMode)
        query.addQueryItem(QStringLiteral("format"), QStringLiteral("eink"));
    if (m_autocrop)
        query.addQueryItem(QStringLiteral("crop"), QStringLiteral("1"));
    if (!query.isEmpty())
        url.setQuery(query);
    return url;
}

void Controller::refreshCurrentPageUrl() {
    if (m_format != QStringLiteral("pdf") || m_bookId.isEmpty())
        return;
    abortPrefetchReplies(this);
    m_prefetchedPages.clear();
    m_inflightPages.clear();
    if (m_pageImageCache)
        m_pageImageCache->clear();
    const QUrl url = pageUrlFor(page());
    m_pageImageUrl = url;
    emit pageImageUrlChanged();
    if (m_ready)
        prefetchAdjacentPages(page());
}

void Controller::toggleEinkMode() {
    m_einkMode = !m_einkMode;
    readerSettings().setValue(QStringLiteral("einkMode"), m_einkMode);
    emit renderOptionsChanged();
    refreshCurrentPageUrl();
}

void Controller::toggleAutocrop() {
    m_autocrop = !m_autocrop;
    readerSettings().setValue(QStringLiteral("autocrop"), m_autocrop);
    m_pageWordsCache.clear();
    m_inflightPageWords.clear();
    emit renderOptionsChanged();
    emit pageWordsChanged();
    refreshCurrentPageUrl();
    fetchVisiblePageWords();
    requestHighlight(page(), m_position);
}

void Controller::setReadingTheme(const QString &theme) {
    const QString normalized = (theme == QStringLiteral("sepia") || theme == QStringLiteral("paper"))
        ? theme : QStringLiteral("dark");
    if (m_readingTheme == normalized)
        return;
    m_readingTheme = normalized;
    readerSettings().setValue(QStringLiteral("readingTheme"), normalized);
    emit readingStyleChanged();
}

void Controller::setReadingFontSize(int size) {
    const int clamped = qBound(18, size, 36);
    if (m_readingFontSize == clamped)
        return;
    m_readingFontSize = clamped;
    readerSettings().setValue(QStringLiteral("readingFontSize"), clamped);
    emit readingStyleChanged();
}

void Controller::setReadingLineHeight(double height) {
    const double clamped = qBound(1.15, height, 1.85);
    if (qFuzzyCompare(m_readingLineHeight, clamped))
        return;
    m_readingLineHeight = clamped;
    readerSettings().setValue(QStringLiteral("readingLineHeight"), clamped);
    emit readingStyleChanged();
}

void Controller::setReadingFontFamily(const QString &family) {
    const QString normalized = (family == QStringLiteral("serif") || family == QStringLiteral("mono"))
        ? family : QStringLiteral("sans");
    if (m_readingFontFamily == normalized)
        return;
    m_readingFontFamily = normalized;
    readerSettings().setValue(QStringLiteral("readingFontFamily"), normalized);
    emit readingStyleChanged();
}

void Controller::setReadingWidthCh(int widthCh) {
    const int clamped = qBound(40, widthCh, 120);
    if (m_readingWidthCh == clamped)
        return;
    m_readingWidthCh = clamped;
    readerSettings().setValue(QStringLiteral("readingWidthCh"), clamped);
    emit readingStyleChanged();
}

void Controller::setReadingAlign(const QString &align) {
    const QString normalized = (align == QStringLiteral("justify"))
        ? QStringLiteral("justify") : QStringLiteral("left");
    if (m_readingAlign == normalized)
        return;
    m_readingAlign = normalized;
    readerSettings().setValue(QStringLiteral("readingAlign"), normalized);
    emit readingStyleChanged();
}

bool Controller::smartJump(const QString &referenceText) {
    const QString source = referenceText.trimmed().isEmpty() ? text() : referenceText.trimmed();
    if (source.isEmpty() || m_parts.isEmpty())
        return false;

    int targetPos = -1;
    const auto firstPartForPage = [this](int targetPage) -> int {
        int fallback = -1;
        for (int i = 0; i < m_parts.size(); ++i) {
            const int partPage = m_parts[i].toMap().value(QStringLiteral("page")).toInt();
            const int normalized = partPage > 0 ? partPage : 1;
            if (normalized == targetPage)
                return i;
            if (fallback < 0 && normalized > targetPage)
                fallback = i;
        }
        return fallback;
    };

    static const QRegularExpression pageRefRe(
        QStringLiteral("(?:p[aá]g(?:ina)?\\.?\\s*)(\\d{1,5})"),
        QRegularExpression::CaseInsensitiveOption);
    const QRegularExpressionMatch pm = pageRefRe.match(source);
    if (pm.hasMatch()) {
        const int targetPage = pm.captured(1).toInt();
        if (targetPage >= 1 && targetPage <= m_pages && targetPage != page()) {
            const int idx = firstPartForPage(targetPage);
            if (idx >= 0)
                targetPos = idx;
        }
    }

    if (targetPos < 0 && !m_toc.isEmpty()) {
        static const QRegularExpression chapterRefRe(
            QStringLiteral("\\bcap[ií]tulo\\s+(\\d{1,4})\\b"),
            QRegularExpression::CaseInsensitiveOption);
        const QRegularExpressionMatch cm = chapterRefRe.match(source);
        if (cm.hasMatch()) {
            const int chapterNum = cm.captured(1).toInt();
            int chapterPage = -1;
            const QRegularExpression explicitTitleRe(
                QStringLiteral("(?:\\bcap[ií]tulo\\s+%1\\b|^\\s*%1(?:[.\\s:\\x{2013}\\x{2014}-]|$))").arg(chapterNum),
                QRegularExpression::CaseInsensitiveOption);
            for (const QVariant &entryVar : m_toc) {
                const QVariantMap entry = entryVar.toMap();
                const QString entryTitle = entry.value(QStringLiteral("title")).toString();
                if (explicitTitleRe.match(entryTitle).hasMatch()) {
                    const int p = entry.value(QStringLiteral("page")).toInt();
                    if (p > 0) {
                        chapterPage = p;
                        break;
                    }
                }
            }
            if (chapterPage < 0 && chapterNum >= 1 && chapterNum <= m_toc.size()) {
                const int p = m_toc.at(chapterNum - 1).toMap().value(QStringLiteral("page")).toInt();
                if (p > 0)
                    chapterPage = p;
            }
            if (chapterPage > 0) {
                const int idx = firstPartForPage(chapterPage);
                if (idx >= 0 && idx != m_position)
                    targetPos = idx;
            }
        }
    }

    if (targetPos < 0) {
        static const QRegularExpression figRe(
            QStringLiteral("\\bfig(?:ura)?\\.?\\s*(\\d+)\\b"),
            QRegularExpression::CaseInsensitiveOption);
        static const QRegularExpression tableRe(
            QStringLiteral("\\btabla\\.?\\s*(\\d+)\\b"),
            QRegularExpression::CaseInsensitiveOption);
        static const QRegularExpression eqRe(
            QStringLiteral("\\b(?:ec(?:uaci[oó]n)?|eq)\\.?\\s*\\(?(\\d+)\\)?(?!\\d)"),
            QRegularExpression::CaseInsensitiveOption);
        static const QRegularExpression citeRe(QStringLiteral("\\[\\s*(\\d+)\\s*\\]"));

        const QRegularExpressionMatch fm = figRe.match(source);
        const QRegularExpressionMatch tm = tableRe.match(source);
        const QRegularExpressionMatch eqm = eqRe.match(source);
        const QRegularExpressionMatch cim = citeRe.match(source);

        QRegularExpression matchRe;
        QRegularExpression defRe;
        bool isNumericCitation = false;

        int bestSourcePos = -1;
        auto consider = [&](const QRegularExpressionMatch &m, const QRegularExpression &candMatch,
                            const QRegularExpression &candDef, bool numericCite) {
            if (m.hasMatch() && (bestSourcePos < 0 || m.capturedStart() < bestSourcePos)) {
                bestSourcePos = int(m.capturedStart());
                matchRe = candMatch;
                defRe = candDef;
                isNumericCitation = numericCite;
            }
        };

        if (fm.hasMatch()) {
            const QString num = fm.captured(1);
            consider(fm,
                     QRegularExpression(QStringLiteral("\\bfig(?:ura)?\\.?\\s*%1\\b").arg(num),
                                        QRegularExpression::CaseInsensitiveOption),
                     QRegularExpression(QStringLiteral("^\\s*fig(?:ura)?\\.?\\s*%1\\s*[:.]").arg(num),
                                        QRegularExpression::CaseInsensitiveOption | QRegularExpression::MultilineOption),
                     false);
        }
        if (tm.hasMatch()) {
            const QString num = tm.captured(1);
            consider(tm,
                     QRegularExpression(QStringLiteral("\\btabla\\.?\\s*%1\\b").arg(num),
                                        QRegularExpression::CaseInsensitiveOption),
                     QRegularExpression(QStringLiteral("^\\s*tabla\\.?\\s*%1\\s*[:.]").arg(num),
                                        QRegularExpression::CaseInsensitiveOption | QRegularExpression::MultilineOption),
                     false);
        }
        if (eqm.hasMatch()) {
            const QString num = eqm.captured(1);
            consider(eqm,
                     QRegularExpression(QStringLiteral("\\b(?:ec(?:uaci[oó]n)?|eq)\\.?\\s*\\(?%1\\)?(?!\\d)").arg(num),
                                        QRegularExpression::CaseInsensitiveOption),
                     QRegularExpression(QStringLiteral("(?:^\\s*(?:ec(?:uaci[oó]n)?|eq)\\.?\\s*\\(?%1\\)?\\s*[:.]|\\(\\s*%1\\s*\\)\\s*$)").arg(num),
                                        QRegularExpression::CaseInsensitiveOption | QRegularExpression::MultilineOption),
                     false);
        }
        if (cim.hasMatch()) {
            const QString num = cim.captured(1);
            consider(cim,
                     QRegularExpression(QStringLiteral("\\[\\s*%1\\s*\\]").arg(num)),
                     QRegularExpression(QStringLiteral("^\\s*\\[\\s*%1\\s*\\](?=\\s|$|[:.)])").arg(num),
                                        QRegularExpression::MultilineOption),
                     true);
        }

        if (matchRe.isValid()) {
            int bestScore = 0;
            const int totalParts = int(m_parts.size());
            const int tailStart = totalParts > 0 ? int(double(totalParts) * 0.7) : 0;
            for (int i = 0; i < totalParts; ++i) {
                if (i == m_position)
                    continue;
                const QString body = m_parts[i].toMap().value(QStringLiteral("text")).toString();
                if (!matchRe.match(body).hasMatch())
                    continue;
                int score = 10;
                if (defRe.isValid() && defRe.match(body).hasMatch())
                    score += 100;
                if (isNumericCitation && i >= tailStart)
                    score += 50;
                if (score > bestScore) {
                    bestScore = score;
                    targetPos = i;
                }
            }
        }
    }

    if (targetPos < 0 || targetPos == m_position)
        return false;
    if (m_jumpStack.size() >= 32)
        m_jumpStack.removeFirst();
    m_jumpStack.append(m_position);
    m_jumpForwardStack.clear();
    emit jumpHistoryChanged();
    seek(targetPos);
    return true;
}

void Controller::jumpBack() {
    if (m_jumpStack.isEmpty())
        return;
    const int prev = m_jumpStack.takeLast();
    if (m_jumpForwardStack.size() >= 32)
        m_jumpForwardStack.removeFirst();
    m_jumpForwardStack.append(m_position);
    emit jumpHistoryChanged();
    seek(prev);
}

void Controller::jumpForward() {
    if (m_jumpForwardStack.isEmpty())
        return;
    const int next = m_jumpForwardStack.takeLast();
    if (m_jumpStack.size() >= 32)
        m_jumpStack.removeFirst();
    m_jumpStack.append(m_position);
    emit jumpHistoryChanged();
    seek(next);
}

void Controller::downloadBackup(const QString &destPath, bool includeBooks) {
    if (m_backupBusy)
        return;
    auto setBackupState = [this](bool busy, bool isError, const QString &status) {
        m_backupBusy = busy;
        m_backupError = isError;
        m_backupStatus = status;
        emit backupChanged();
    };
    if (!m_ready) {
        setBackupState(false, true, tr("El servidor local no está listo."));
        return;
    }
    QString trimmed = destPath.trimmed();
    if (trimmed.startsWith(QStringLiteral("~/")))
        trimmed = QDir::homePath() + trimmed.mid(1);
    const QUrl parsed(trimmed);
    const QString localPath = parsed.isLocalFile() ? parsed.toLocalFile() : trimmed;
    if (localPath.isEmpty()) {
        setBackupState(false, true, tr("Indicá una ruta de destino para el respaldo."));
        return;
    }
    setBackupState(true, false, tr("Generando respaldo…"));

    QUrl url = m_base.resolved(QUrl(QStringLiteral("/api/backup")));
    QUrlQuery query;
    query.addQueryItem(QStringLiteral("include_books"), includeBooks ? QStringLiteral("1") : QStringLiteral("0"));
    url.setQuery(query);
    QNetworkRequest request(url);
    request.setTransferTimeout(120000);
    QNetworkReply *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply, localPath, setBackupState] {
        reply->deleteLater();
        const QByteArray body = reply->isOpen() ? reply->readAll() : QByteArray();
        if (reply->error() != QNetworkReply::NoError) {
            const QString detail = QJsonDocument::fromJson(body).object().value(QStringLiteral("error")).toString();
            setBackupState(false, true, detail.isEmpty() ? tr("No se pudo descargar el respaldo.") : detail);
            return;
        }
        if (body.isEmpty()) {
            setBackupState(false, true, tr("El respaldo recibido está vacío."));
            return;
        }
        const QString parentDir = QFileInfo(localPath).absolutePath();
        if (!parentDir.isEmpty())
            QDir().mkpath(parentDir);
        QSaveFile out(localPath);
        if (!out.open(QIODevice::WriteOnly) || out.write(body) != body.size() || !out.commit()) {
            out.cancelWriting();
            setBackupState(false, true, tr("No se pudo guardar el respaldo en %1.").arg(localPath));
            return;
        }
        const int kb = qMax(1, int((body.size() + 1023) / 1024));
        setBackupState(false, false, tr("Respaldo guardado (%1 KB) en %2.").arg(kb).arg(QFileInfo(localPath).fileName()));
    });
}

void Controller::restoreBackup(const QString &srcPath) {
    if (m_backupBusy)
        return;
    auto setBackupState = [this](bool busy, bool isError, const QString &status) {
        m_backupBusy = busy;
        m_backupError = isError;
        m_backupStatus = status;
        emit backupChanged();
    };
    if (!m_ready) {
        setBackupState(false, true, tr("El servidor local no está listo."));
        return;
    }
    QString trimmed = srcPath.trimmed();
    if (trimmed.startsWith(QStringLiteral("~/")))
        trimmed = QDir::homePath() + trimmed.mid(1);
    const QUrl parsed(trimmed);
    const QString localPath = parsed.isLocalFile() ? parsed.toLocalFile() : trimmed;
    if (localPath.isEmpty()) {
        setBackupState(false, true, tr("Indicá la ruta del archivo ZIP a restaurar."));
        return;
    }
    if (!QFileInfo(localPath).isFile()) {
        setBackupState(false, true, tr("La ruta indicada no es un archivo válido: %1.").arg(localPath));
        return;
    }
    QFile file(localPath);
    if (!file.open(QIODevice::ReadOnly)) {
        setBackupState(false, true, tr("No se pudo leer el archivo %1.").arg(localPath));
        return;
    }
    constexpr qint64 maxBackupBytes = 256LL * 1024 * 1024;
    if (file.size() > maxBackupBytes) {
        file.close();
        setBackupState(false, true, tr("El archivo ZIP supera el límite máximo de 256 MB."));
        return;
    }
    const QByteArray data = file.readAll();
    file.close();
    if (data.isEmpty()) {
        setBackupState(false, true, tr("El archivo ZIP está vacío."));
        return;
    }
    setBackupState(true, false, tr("Restaurando respaldo…"));

    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/api/restore"))));
    request.setTransferTimeout(120000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/zip"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(request, data);
    connect(reply, &QNetworkReply::finished, this, [this, reply, setBackupState] {
        reply->deleteLater();
        const QByteArray body = reply->isOpen() ? reply->readAll() : QByteArray();
        const QJsonObject obj = QJsonDocument::fromJson(body).object();
        if (reply->error() != QNetworkReply::NoError) {
            const QString detail = obj.value(QStringLiteral("error")).toString();
            setBackupState(false, true, detail.isEmpty() ? tr("No se pudo restaurar el respaldo.") : detail);
            return;
        }
        abortPrefetchReplies(this);
        m_prefetchedPages.clear();
        m_inflightPages.clear();
        if (m_pageImageCache)
            m_pageImageCache->clear();
        m_progressDirty = false;
        m_progressTimer.stop();
        refreshLibrary();
        refreshSyncPanel();
        if (!m_bookId.isEmpty()) {
            const QString targetBookId = m_bookId;
            const QString bookPath = QStringLiteral("/books/%1")
                .arg(QString::fromLatin1(QUrl::toPercentEncoding(targetBookId)));
            QNetworkRequest bookReq(m_base.resolved(QUrl(bookPath)));
            bookReq.setTransferTimeout(15000);
            QNetworkReply *bookReply = m_network->get(bookReq);
            connect(bookReply, &QNetworkReply::finished, this, [this, bookReply, targetBookId] {
                bookReply->deleteLater();
                if (!m_ready || m_bookId != targetBookId)
                    return;
                const QJsonObject book = QJsonDocument::fromJson(bookReply->readAll()).object();
                const QJsonArray parts = book.value(QStringLiteral("parts")).toArray();
                cancelConversation(true);
                ++m_revision;
                if (m_speech) {
                    m_speech->abort();
                    m_speech = nullptr;
                }
                clearAudio();
                resetNarration();
                abortPrefetchReplies(this);
                m_prefetchedPages.clear();
                m_inflightPages.clear();
                if (m_pageImageCache)
                    m_pageImageCache->clear();
                if (bookReply->error() != QNetworkReply::NoError || parts.isEmpty()) {
                    if (m_pendingJumpBook == targetBookId) {
                        m_pendingJumpBook.clear();
                        m_pendingJumpFragment = -1;
                        m_pendingJumpPage = -1;
                    }
                    m_jumpStack.clear();
                    m_jumpForwardStack.clear();
                    emit jumpHistoryChanged();
                    if (!m_annotations.isEmpty()) {
                        m_annotations.clear();
                        emit annotationsChanged();
                    }
                    if (!m_toc.isEmpty()) {
                        m_toc.clear();
                        emit tocChanged();
                    }
                    setHighlight(QStringLiteral("{\"locatable\":false}"));
                    setParts({});
                    setPosition(0);
                    setTitle({});
                    setPages(1);
                    setFormat({});
                    setPageImageUrl({});
                    setBookId({});
                    setMode(QStringLiteral("paused"));
                    setCommandFeedback(tr("El libro abierto ya no existe en el respaldo restaurado."));
                    return;
                }
                QVariantList loaded;
                loaded.reserve(parts.size());
                for (const QJsonValue &part : parts) {
                    const QJsonObject object = part.toObject();
                    QString bType = object.value(QStringLiteral("block_type")).toString();
                    if (bType.isEmpty())
                        bType = object.value(QStringLiteral("blockType")).toString();
                    if (bType.isEmpty())
                        bType = object.value(QStringLiteral("type")).toString();
                    QVariantMap partMap{{QStringLiteral("page"), object.value(QStringLiteral("page")).toInt(1)},
                                        {QStringLiteral("text"), object.value(QStringLiteral("text")).toString()}};
                    if (!bType.isEmpty())
                        partMap.insert(QStringLiteral("block_type"), bType.toLower());
                    loaded.append(partMap);
                }
                setTitle(book.value(QStringLiteral("title")).toString());
                setPages(qMax(1, book.value(QStringLiteral("pages")).toInt(1)));
                setParts(loaded);
                const int restoredPos = qBound(0, book.value(QStringLiteral("position")).toInt(0), loaded.size() - 1);
                setPosition(restoredPos);
                setFormat(book.value(QStringLiteral("kind")).toString());
                const QUrl url = pageUrlFor(page());
                if (m_pageImageUrl == url) {
                    emit pageImageUrlChanged();
                    if (m_format == QStringLiteral("pdf") && m_ready && !m_bookId.isEmpty())
                        prefetchAdjacentPages(page());
                } else {
                    setPageImageUrl(url);
                }
                m_pageEnteredEpoch = QDateTime::currentSecsSinceEpoch();
                m_lastStatsPage = page();
                setMode(QStringLiteral("paused"));
                refreshPageBlocks(page());
                if (m_format == QStringLiteral("pdf") && !m_textView)
                    fetchVisiblePageWords();
                if (m_format == QStringLiteral("pdf") || m_format == QStringLiteral("epub")) {
                    m_narrationBook = targetBookId;
                    if (book.value(QStringLiteral("narrationSaved")).toBool())
                        m_savedVoices.insert(QStringLiteral("local"));
                    if (book.value(QStringLiteral("cloudNarrationSaved")).toBool())
                        m_savedVoices.insert(QStringLiteral("cloud"));
                    m_narrationSaved = m_savedVoices.contains(m_voiceMode);
                    m_prepareIndex = m_position;
                    emit narrationSaveChanged();
                    pumpNarration();
                }
                if (m_format == QStringLiteral("pdf") && !m_textView)
                    requestHighlight(page(), m_position);
                refreshAnnotations();
                refreshToc();
            });
        } else {
            refreshAnnotations();
        }
        setBackupState(false, false, tr("Respaldo restaurado correctamente."));
    });
}

void Controller::refreshSyncPanel() {
    if (!m_ready)
        return;

    QNetworkRequest devRequest(m_base.resolved(QUrl(QStringLiteral("/api/devices"))));
    devRequest.setTransferTimeout(15000);
    QNetworkReply *devReply = m_network->get(devRequest);
    connect(devReply, &QNetworkReply::finished, this, [this, devReply] {
        devReply->deleteLater();
        if (devReply->error() != QNetworkReply::NoError)
            return;
        const QJsonObject obj = QJsonDocument::fromJson(devReply->readAll()).object();
        QVariantList list;
        for (const QJsonValue &v : obj.value(QStringLiteral("devices")).toArray())
            list.append(v.toObject().toVariantMap());
        m_devices = list;
        emit syncPanelChanged();
    });

    QNetworkRequest statsRequest(m_base.resolved(QUrl(QStringLiteral("/api/sync/stats"))));
    statsRequest.setTransferTimeout(15000);
    QNetworkReply *statsReply = m_network->get(statsRequest);
    connect(statsReply, &QNetworkReply::finished, this, [this, statsReply] {
        statsReply->deleteLater();
        if (statsReply->error() != QNetworkReply::NoError)
            return;
        const QJsonObject obj = QJsonDocument::fromJson(statsReply->readAll()).object();
        m_readingStats = obj.toVariantMap();
        emit syncPanelChanged();
    });
}

void Controller::sendCurrentBookToDevice(const QString &deviceId) {
    if (!m_ready || m_bookId.isEmpty())
        return;
    const QString safeDev = deviceId.trimmed().isEmpty() ? QStringLiteral("tablet") : deviceId.trimmed();
    const QUrl url = m_base.resolved(QUrl(QStringLiteral("/api/devices/%1/queue")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(safeDev)))));
    QNetworkRequest req(url);
    req.setTransferTimeout(15000);
    req.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    req.setRawHeader("Origin", m_base.toString().toUtf8());
    const QJsonObject payload{
        {QStringLiteral("book_id"), m_bookId},
        {QStringLiteral("title"), m_title},
    };
    QNetworkReply *reply = m_network->post(req, QJsonDocument(payload).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, this, [this, reply, safeDev] {
        reply->deleteLater();
        if (reply->error() != QNetworkReply::NoError) {
            m_syncStatus = tr("No se pudo encolar para %1.").arg(safeDev);
        } else {
            m_syncStatus = tr("Encolado «%1» para %2.").arg(m_title, safeDev);
            refreshSyncPanel();
        }
        emit syncPanelChanged();
    });
}

void Controller::triggerSync() {
    if (!m_ready)
        return;
    QNetworkRequest req(m_base.resolved(QUrl(QStringLiteral("/api/sync/trigger"))));
    req.setTransferTimeout(15000);
    req.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    req.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(req, QByteArrayLiteral("{}"));
    connect(reply, &QNetworkReply::finished, this, [this, reply] {
        reply->deleteLater();
        if (reply->error() != QNetworkReply::NoError) {
            m_syncStatus = tr("Error al sincronizar.");
        } else {
            const QJsonObject obj = QJsonDocument::fromJson(reply->readAll()).object();
            if (obj.value(QStringLiteral("ok")).toBool())
                m_syncStatus = tr("Sincronización completa.");
            else
                m_syncStatus = tr("Modo local (sin hub remoto configurado).");
        }
        emit syncPanelChanged();
        refreshSyncPanel();
    });
}

void Controller::searchMemory(const QString &query) {
    if (!m_ready)
        return;
    const QString trimmed = query.trimmed();
    if (trimmed.isEmpty()) {
        m_memoryResults.clear();
        emit syncPanelChanged();
        return;
    }
    QUrl url = m_base.resolved(QUrl(QStringLiteral("/api/sync/memory")));
    QUrlQuery q;
    q.addQueryItem(QStringLiteral("q"), trimmed);
    url.setQuery(q);
    QNetworkRequest req(url);
    req.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(req);
    connect(reply, &QNetworkReply::finished, this, [this, reply] {
        reply->deleteLater();
        if (reply->error() != QNetworkReply::NoError)
            return;
        const QJsonObject obj = QJsonDocument::fromJson(reply->readAll()).object();
        QVariantList results;
        for (const QJsonValue &v : obj.value(QStringLiteral("results")).toArray())
            results.append(v.toObject().toVariantMap());
        m_memoryResults = results;
        emit syncPanelChanged();
    });
}

void Controller::prefetchAdjacentPages(int currentPage) {
    if (!m_ready || m_format != QStringLiteral("pdf") || m_bookId.isEmpty() || !m_pageImageCache)
        return;
    const QList<int> targets = m_spreadMode
        ? QList<int>{currentPage, currentPage + 1, currentPage + 2, currentPage + 3, currentPage - 1, currentPage - 2}
        : QList<int>{currentPage, currentPage + 1, currentPage + 2, currentPage - 1, currentPage - 2};
    const quint64 gen = m_pageImageCache->currentGeneration();
    for (int target : targets) {
        if (target < 1 || target > m_pages || m_prefetchedPages.contains(target))
            continue;
        const QString cacheKey = cacheKeyFor(target);
        if (m_inflightPages.contains(cacheKey) || m_pageImageCache->contains(cacheKey))
            continue;
        m_inflightPages.insert(cacheKey);
        const QUrl url = pageUrlFor(target);
        QNetworkRequest request(url);
        request.setPriority(QNetworkRequest::LowPriority);
        request.setAttribute(QNetworkRequest::CacheLoadControlAttribute, QNetworkRequest::PreferCache);
        request.setTransferTimeout(15000);
        QNetworkReply *reply = m_network->get(request);
        trackPrefetchReply(this, reply);
        connect(reply, &QNetworkReply::finished, this, [this, reply, cacheKey, cache = m_pageImageCache, gen, target] {
            untrackPrefetchReply(this, reply);
            reply->deleteLater();
            if (!cache || gen != cache->currentGeneration())
                return;
            if (reply->error() != QNetworkReply::NoError) {
                m_inflightPages.remove(cacheKey);
                return;
            }
            const QByteArray bytes = reply->readAll();
            auto *watcher = new QFutureWatcher<bool>(this);
            connect(watcher, &QFutureWatcher<bool>::finished, this, [this, watcher, cacheKey, cache, gen, target] {
                const bool inserted = watcher->result();
                watcher->deleteLater();
                if (!cache || gen != cache->currentGeneration())
                    return;
                m_inflightPages.remove(cacheKey);
                if (inserted) {
                    m_prefetchedPages.insert(target);
                    constexpr int maxPrefetchedPages = 64;
                    if (m_prefetchedPages.size() > maxPrefetchedPages) {
                        const int cur = page();
                        for (auto it = m_prefetchedPages.begin(); it != m_prefetchedPages.end(); ) {
                            if (qAbs(*it - cur) > 16)
                                it = m_prefetchedPages.erase(it);
                            else
                                ++it;
                        }
                    }
                    const int cur = page();
                    const bool isSpreadSibling = m_spreadMode
                        && ((cur >= 2 && cur % 2 == 0 && target == cur + 1)
                            || (cur >= 3 && cur % 2 == 1 && target == cur - 1));
                    if (target == cur || isSpreadSibling)
                        emit pageImageUrlChanged();
                }
            });
            watcher->setFuture(QtConcurrent::run([bytes, cacheKey, cache, gen] {
                QImage img;
                if (!img.loadFromData(bytes, "PNG"))
                    return false;
                return cache->insertForGeneration(cacheKey, img, gen);
            }));
        });
    }
}

void Controller::executeActions(const QJsonArray &actions) {
    bool needsAnnotationsRefresh = false;
    for (const QJsonValue &entry : actions) {
        if (!entry.isObject())
            continue;
        const QJsonObject action = entry.toObject();
        const QString type = action.value(QStringLiteral("type")).toString();
        if (type == QStringLiteral("go_to_page")) {
            goToPage(action.value(QStringLiteral("page")).toInt(1));
        } else if (type == QStringLiteral("go_to_fragment")) {
            const int target = action.value(QStringLiteral("position"))
                                   .toInt(action.value(QStringLiteral("fragment_idx")).toInt(m_position));
            seek(target);
        } else if (type == QStringLiteral("open_book")) {
            const QString id = action.value(QStringLiteral("book_id"))
                                   .toString(action.value(QStringLiteral("id")).toString());
            if (!id.isEmpty())
                openBook(id);
        } else if (type == QStringLiteral("highlight") || type == QStringLiteral("bookmark")
                   || type == QStringLiteral("undo_last_action")
                   || type == QStringLiteral("delete_annotation")
                   || type == QStringLiteral("update_annotation")) {
            needsAnnotationsRefresh = true;
        } else if (type == QStringLiteral("search")) {
            const QString query = action.value(QStringLiteral("query")).toString().trimmed();
            if (!query.isEmpty()) {
                searchBook(query);
                emit searchRequested(query);
            }
        } else if (type == QStringLiteral("set_speed")) {
            if (action.contains(QStringLiteral("rate")))
                setPlaybackSpeed(action.value(QStringLiteral("rate")).toDouble(1.0));
        } else if (type == QStringLiteral("playback")) {
            const QString cmd = action.value(QStringLiteral("command")).toString();
            if (cmd == QStringLiteral("play"))
                play();
            else if (cmd == QStringLiteral("pause"))
                pause();
            else if (cmd == QStringLiteral("next"))
                nextPart();
            else if (cmd == QStringLiteral("prev") || cmd == QStringLiteral("previous"))
                previousPart();
        }
    }
    if (needsAnnotationsRefresh)
        refreshAnnotations();
}

void Controller::goToPage(int targetPage) {
    if (m_parts.isEmpty())
        return;
    const int clamped = qBound(1, targetPage, qMax(1, m_pages));
    int best = -1;
    for (int i = 0; i < m_parts.size(); ++i) {
        const int p = m_parts.at(i).toMap().value(QStringLiteral("page")).toInt();
        const int pageNum = p > 0 ? p : 1;
        if (pageNum == clamped) {
            best = i;
            break;
        }
        if (best < 0 && pageNum > clamped)
            best = i;
    }
    if (best < 0)
        best = m_parts.size() - 1;
    seek(best);
    if (m_format == QStringLiteral("pdf") && !m_textView)
        fetchVisiblePageWords();
}

void Controller::setPlaybackSpeed(double rate) {
    const double clamped = qBound(0.75, rate, 2.0);
    if (qFuzzyCompare(clamped, m_playbackSpeed))
        return;
    m_playbackSpeed = clamped;
    readerSettings().setValue(QStringLiteral("playbackSpeed"), clamped);
    emit playbackSpeedChanged();
    persistPlaybackSpeed(clamped);
}

void Controller::cyclePlaybackSpeed() {
    static constexpr double steps[] = {0.75, 1.0, 1.25, 1.5, 1.75, 2.0};
    int next = 0;
    for (int i = 0; i < 6; ++i) {
        if (m_playbackSpeed < steps[i] - 0.01) {
            next = i;
            break;
        }
    }
    setPlaybackSpeed(steps[next]);
}

void Controller::persistPlaybackSpeed(double rate) {
    if (!m_ready || m_base.isEmpty())
        return;
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/config"))));
    request.setTransferTimeout(10000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->post(request, QJsonDocument(QJsonObject{
        {QStringLiteral("playback_speed"), rate}
    }).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, reply, &QNetworkReply::deleteLater);
}

void Controller::refreshAnnotations() {
    if (!m_ready || m_bookId.isEmpty())
        return;
    const QString id = m_bookId;
    const QString path = QStringLiteral("/books/%1/annotations")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(id)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply, id] {
        reply->deleteLater();
        if (!m_ready || id != m_bookId || reply->error() != QNetworkReply::NoError)
            return;
        const QJsonDocument doc = QJsonDocument::fromJson(reply->readAll());
        const QJsonArray arr = doc.isArray()
            ? doc.array()
            : doc.object().value(QStringLiteral("annotations")).toArray();
        QVariantList loaded;
        loaded.reserve(arr.size());
        for (const QJsonValue &v : arr)
            if (v.isObject())
                loaded.append(v.toObject().toVariantMap());
        if (loaded == m_annotations)
            return;
        m_annotations = loaded;
        emit annotationsChanged();
    });
}

QString Controller::rangeText(int startIdx, int endIdx) const {
    if (m_parts.isEmpty())
        return {};
    const int maxIdx = m_parts.size() - 1;
    const int clampedStart = qBound(0, startIdx, maxIdx);
    const int clampedEnd = qBound(0, endIdx, maxIdx);
    const int lo = qMin(clampedStart, clampedEnd);
    const int hi = qMax(clampedStart, clampedEnd);
    QStringList chunks;
    chunks.reserve(hi - lo + 1);
    for (int i = lo; i <= hi; ++i) {
        const QString partText = m_parts.at(i).toMap().value(QStringLiteral("text")).toString().trimmed();
        if (!partText.isEmpty())
            chunks.append(partText);
    }
    QString joined = chunks.join(QLatin1Char(' ')).simplified();
    constexpr int maxQuoteChars = 4000;
    if (joined.size() > maxQuoteChars)
        joined.truncate(maxQuoteChars);
    return joined;
}

void Controller::addAnnotation(const QString &note, const QString &color) {
    if (!m_ready || m_bookId.isEmpty() || m_parts.isEmpty())
        return;
    const QString id = m_bookId;
    const QString path = QStringLiteral("/books/%1/annotations")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(id)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    const QString safeColor = color.isEmpty() ? QStringLiteral("yellow") : color;
    QNetworkReply *reply = m_network->post(request, QJsonDocument(QJsonObject{
        {QStringLiteral("fragment_idx"), m_position},
        {QStringLiteral("page"), page()},
        {QStringLiteral("quote"), text()},
        {QStringLiteral("note"), note.trimmed()},
        {QStringLiteral("color"), safeColor},
        {QStringLiteral("source"), QStringLiteral("user")}
    }).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, this, [this, reply, id] {
        reply->deleteLater();
        if (!m_ready || id != m_bookId)
            return;
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo guardar la nota."));
            return;
        }
        refreshAnnotations();
    });
}

void Controller::addAnnotationRange(int startIdx, int endIdx, const QString &note, const QString &color) {
    if (!m_ready || m_bookId.isEmpty() || m_parts.isEmpty())
        return;
    const int maxIdx = m_parts.size() - 1;
    const int clampedStart = qBound(0, startIdx, maxIdx);
    const int clampedEnd = qBound(0, endIdx, maxIdx);
    const int lo = qMin(clampedStart, clampedEnd);
    const int hi = qMax(clampedStart, clampedEnd);
    const int startPage = m_parts.at(lo).toMap().value(QStringLiteral("page")).toInt();
    const QString quote = rangeText(lo, hi);
    const QString id = m_bookId;
    const QString path = QStringLiteral("/books/%1/annotations")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(id)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    const QString safeColor = color.isEmpty() ? QStringLiteral("yellow") : color;
    QNetworkReply *reply = m_network->post(request, QJsonDocument(QJsonObject{
        {QStringLiteral("fragment_idx"), lo},
        {QStringLiteral("page"), startPage > 0 ? startPage : page()},
        {QStringLiteral("quote"), quote},
        {QStringLiteral("note"), note.trimmed()},
        {QStringLiteral("color"), safeColor},
        {QStringLiteral("source"), QStringLiteral("user")}
    }).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, this, [this, reply, id] {
        reply->deleteLater();
        if (!m_ready || id != m_bookId)
            return;
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo guardar la nota."));
            return;
        }
        refreshAnnotations();
    });
}

void Controller::addAnnotationQuote(const QString &quote, const QString &note, const QString &color, int targetPage, const QString &rectJson) {
    QString trimmedQuote = quote.trimmed();
    if (!m_ready || m_bookId.isEmpty() || trimmedQuote.isEmpty())
        return;
    constexpr int maxQuoteChars = 4000;
    if (trimmedQuote.size() > maxQuoteChars)
        trimmedQuote.truncate(maxQuoteChars);
    const QString id = m_bookId;
    const QString path = QStringLiteral("/books/%1/annotations")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(id)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    const int effPage = targetPage > 0 ? targetPage : page();
    int resolvedFragIdx = m_position;
    if ((targetPage <= 0 || targetPage == page()) && !m_pageBlocks.isEmpty()) {
        int lineBreak = -1;
        for (int i = 0; i < trimmedQuote.size() && i < 64; ++i) {
            const QChar c = trimmedQuote.at(i);
            if (c == QLatin1Char('\n') || c == QLatin1Char('\r')
                || c == QChar(0x2028) || c == QChar(0x2029)) {
                lineBreak = i;
                break;
            }
        }
        const QString firstLine = (lineBreak > 0 ? trimmedQuote.left(lineBreak) : trimmedQuote).trimmed();
        const QString probe = (firstLine.isEmpty() ? trimmedQuote : firstLine).left(32);
        for (const QVariant &entry : m_pageBlocks) {
            const QVariantMap block = entry.toMap();
            const QString bText = block.value(QStringLiteral("text")).toString();
            if (bText.isEmpty())
                continue;
            const bool matches = bText.contains(trimmedQuote, Qt::CaseInsensitive)
                || (!probe.isEmpty() && bText.contains(probe, Qt::CaseInsensitive));
            if (matches) {
                bool okIdx = false;
                const int fragIdx = block.value(QStringLiteral("fragment_idx")).toInt(&okIdx);
                if (okIdx && fragIdx >= 0)
                    resolvedFragIdx = fragIdx;
                break;
            }
        }
    }
    const QString safeColor = color.isEmpty() ? QStringLiteral("yellow") : color;
    QJsonObject payload{
        {QStringLiteral("fragment_idx"), resolvedFragIdx},
        {QStringLiteral("page"), effPage},
        {QStringLiteral("quote"), trimmedQuote},
        {QStringLiteral("note"), note.trimmed()},
        {QStringLiteral("color"), safeColor},
        {QStringLiteral("source"), QStringLiteral("user")}
    };
    const QString trimmedRect = rectJson.trimmed();
    if (!trimmedRect.isEmpty())
        payload.insert(QStringLiteral("rect_json"), trimmedRect);
    QNetworkReply *reply = m_network->post(request, QJsonDocument(payload).toJson(QJsonDocument::Compact));
    connect(reply, &QNetworkReply::finished, this, [this, reply, id] {
        reply->deleteLater();
        if (!m_ready || id != m_bookId)
            return;
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo guardar la nota."));
            return;
        }
        refreshAnnotations();
    });
}

void Controller::updateAnnotation(const QString &id, const QString &note, const QString &color) {
    if (!m_ready || m_bookId.isEmpty() || id.isEmpty())
        return;
    const QString book = m_bookId;
    const QString trimmedNote = note.trimmed();
    const QString safeColor = color.isEmpty() ? QStringLiteral("yellow") : color;
    const QVariantList previous = m_annotations;
    QVariantList updated;
    updated.reserve(m_annotations.size());
    bool found = false;
    for (const QVariant &entry : m_annotations) {
        QVariantMap map = entry.toMap();
        if (map.value(QStringLiteral("id")).toString() == id) {
            map.insert(QStringLiteral("note"), trimmedNote);
            map.insert(QStringLiteral("color"), safeColor);
            found = true;
        }
        updated.append(map);
    }
    if (found) {
        m_annotations = updated;
        emit annotationsChanged();
    }
    const QString path = QStringLiteral("/books/%1/annotations/%2")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(book)),
             QString::fromLatin1(QUrl::toPercentEncoding(id)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    const QByteArray payload = QJsonDocument(QJsonObject{
        {QStringLiteral("note"), trimmedNote},
        {QStringLiteral("color"), safeColor}
    }).toJson(QJsonDocument::Compact);
    QNetworkReply *reply = m_network->sendCustomRequest(request, QByteArrayLiteral("PATCH"), payload);
    connect(reply, &QNetworkReply::finished, this, [this, reply, book, id, previous, found] {
        reply->deleteLater();
        if (!m_ready || book != m_bookId)
            return;
        if (reply->error() != QNetworkReply::NoError) {
            if (found) {
                m_annotations = previous;
                emit annotationsChanged();
            }
            setError(tr("No se pudo actualizar la nota."));
            return;
        }
        const QJsonObject obj = QJsonDocument::fromJson(reply->readAll()).object();
        if (obj.contains(QStringLiteral("id"))) {
            QVariantList merged;
            merged.reserve(m_annotations.size());
            bool replaced = false;
            for (const QVariant &entry : m_annotations) {
                if (entry.toMap().value(QStringLiteral("id")).toString() == id) {
                    merged.append(obj.toVariantMap());
                    replaced = true;
                } else {
                    merged.append(entry);
                }
            }
            if (replaced && merged != m_annotations) {
                m_annotations = merged;
                emit annotationsChanged();
            }
            return;
        }
        refreshAnnotations();
    });
}

void Controller::deleteAnnotation(const QString &id) {
    if (!m_ready || m_bookId.isEmpty() || id.isEmpty())
        return;
    const QString book = m_bookId;
    const QVariantList previous = m_annotations;
    QVariantList updated;
    updated.reserve(m_annotations.size());
    bool removed = false;
    for (const QVariant &entry : m_annotations) {
        if (entry.toMap().value(QStringLiteral("id")).toString() == id) {
            removed = true;
            continue;
        }
        updated.append(entry);
    }
    if (removed) {
        m_annotations = updated;
        emit annotationsChanged();
    }
    const QString path = QStringLiteral("/books/%1/annotations/%2")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(book)),
             QString::fromLatin1(QUrl::toPercentEncoding(id)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->deleteResource(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply, book, previous, removed] {
        reply->deleteLater();
        if (!m_ready || book != m_bookId)
            return;
        if (reply->error() != QNetworkReply::NoError) {
            if (removed) {
                m_annotations = previous;
                emit annotationsChanged();
            }
            setError(tr("No se pudo eliminar la nota."));
            return;
        }
        refreshAnnotations();
    });
}

void Controller::exportAnnotationsMarkdown() {
    if (!m_ready || m_bookId.isEmpty())
        return;
    const QString book = m_bookId;
    const QString path = QStringLiteral("/books/%1/annotations/export.md")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(book)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply, book] {
        reply->deleteLater();
        if (!m_ready || book != m_bookId)
            return;
        if (reply->error() != QNetworkReply::NoError) {
            setError(tr("No se pudo exportar las notas."));
            return;
        }
        m_exportedMarkdown = QString::fromUtf8(reply->readAll());
        emit exportedMarkdownChanged();
        if (QClipboard *cb = QGuiApplication::clipboard())
            cb->setText(m_exportedMarkdown);
        setCommandFeedback(tr("Notas exportadas a Markdown en el portapapeles."));
    });
}

void Controller::refreshToc() {
    if (!m_ready || m_bookId.isEmpty())
        return;
    const QString id = m_bookId;
    const QString path = QStringLiteral("/books/%1/toc")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(id)));
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply, id] {
        reply->deleteLater();
        if (!m_ready || id != m_bookId || reply->error() != QNetworkReply::NoError)
            return;
        const QJsonDocument doc = QJsonDocument::fromJson(reply->readAll());
        const QJsonArray arr = doc.isArray()
            ? doc.array()
            : doc.object().value(QStringLiteral("toc")).toArray();
        QVariantList loaded;
        loaded.reserve(arr.size());
        for (const QJsonValue &v : arr)
            if (v.isObject())
                loaded.append(v.toObject().toVariantMap());
        if (loaded == m_toc)
            return;
        m_toc = loaded;
        emit tocChanged();
    });
}

void Controller::searchBook(const QString &query) {
    const QString trimmed = query.trimmed();
    if (m_searchQuery != trimmed) {
        m_searchQuery = trimmed;
        emit searchQueryChanged();
    }
    m_pendingSearch = trimmed;
    if (m_searchReply) {
        m_searchReply->abort();
        m_searchReply = nullptr;
    }
    if (!m_ready || trimmed.isEmpty()) {
        m_searchDebounce.stop();
        if (!m_searchResults.isEmpty()) {
            m_searchResults.clear();
            emit searchResultsChanged();
        }
        return;
    }
    m_searchDebounce.start();
}

void Controller::setSearchAllBooks(bool allBooks) {
    if (m_searchAllBooks == allBooks)
        return;
    m_searchAllBooks = allBooks;
    emit searchAllBooksChanged();
    if (m_ready && !m_searchQuery.isEmpty()) {
        m_searchDebounce.stop();
        executeSearchBook(m_searchQuery);
    }
}

void Controller::executeSearchBook(const QString &trimmed) {
    if (!m_ready || trimmed.isEmpty())
        return;
    if (m_searchReply) {
        m_searchReply->abort();
        m_searchReply = nullptr;
    }
    QUrl url = m_base.resolved(QUrl(QStringLiteral("/search")));
    QUrlQuery q;
    q.addQueryItem(QStringLiteral("q"), trimmed);
    if (!m_searchAllBooks && !m_bookId.isEmpty())
        q.addQueryItem(QStringLiteral("book_id"), m_bookId);
    url.setQuery(q);
    QNetworkRequest request(url);
    request.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(request);
    m_searchReply = reply;
    connect(reply, &QNetworkReply::finished, this, [this, reply, trimmed] {
        reply->deleteLater();
        if (m_searchReply == reply)
            m_searchReply = nullptr;
        if (!m_ready || trimmed != m_searchQuery || reply->error() != QNetworkReply::NoError)
            return;
        const QJsonDocument doc = QJsonDocument::fromJson(reply->readAll());
        const QJsonArray arr = doc.isArray()
            ? doc.array()
            : doc.object().value(QStringLiteral("results")).toArray();
        QVariantList loaded;
        loaded.reserve(arr.size());
        for (const QJsonValue &v : arr)
            if (v.isObject())
                loaded.append(v.toObject().toVariantMap());
        m_searchResults = loaded;
        emit searchResultsChanged();
    });
}

void Controller::setBookId(const QString &id) {
    if (m_bookId == id)
        return;
    m_bookId = id;
    emit bookIdChanged();
}

void Controller::setCommandFeedback(const QString &feedback) {
    if (m_commandFeedback == feedback)
        return;
    m_commandFeedback = feedback;
    emit commandFeedbackChanged();
}

void Controller::toggleFollowReader() {
    m_followReader = !m_followReader;
    emit followReaderChanged();
    if (m_followReader && m_format == QStringLiteral("pdf") && !m_textView && !m_parts.isEmpty())
        requestHighlight(page(), m_position);
}

void Controller::setHighlight(const QString &highlight) {
    if (m_highlight == highlight)
        return;
    m_highlight = highlight;
    emit highlightChanged();
}

void Controller::requestHighlight(int page, int position) {
    if (!m_ready || m_format != QStringLiteral("pdf") || m_textView || m_parts.isEmpty()) {
        setHighlight(QStringLiteral("{\"locatable\":false}"));
        return;
    }
    if (m_highlightReply) {
        QNetworkReply *stale = m_highlightReply;
        m_highlightReply = nullptr;
        stale->abort();
    }
    const QString cropQuery = m_autocrop ? QStringLiteral("&crop=1") : QString();
    QUrl url = m_base.resolved(QUrl(QStringLiteral("/books/%1/page/%2/locate?position=%3%4")
        .arg(QString::fromUtf8(QUrl::toPercentEncoding(m_bookId))).arg(page).arg(position).arg(cropQuery)));
    QNetworkRequest request(url);
    request.setTransferTimeout(15000);
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    QNetworkReply *reply = m_network->get(request);
    m_highlightReply = reply;
    connect(reply, &QNetworkReply::finished, this, [this, reply] {
        reply->deleteLater();
        if (m_highlightReply != reply)
            return;
        m_highlightReply = nullptr;
        if (!m_ready || reply->error() != QNetworkReply::NoError || !reply->isOpen())
            return;
        setHighlight(QString::fromUtf8(reply->readAll()));
    });
}

void Controller::toggleTextView() {
    setTextView(!m_textView);
}

void Controller::importBook() {
    if (!m_ready)
        return;
    if (!m_filePicker) {
        fail(tr("No hay seleccionador de archivos disponible."));
        return;
    }
    m_filePicker->pickFile([this](const QString &path) {
        if (path.isEmpty())
            return;
        QMetaObject::invokeMethod(this, [this, path] { importBook(path); });
    });
}

void Controller::importBookPath(const QString &pathOrUrl) {
    const QString trimmed = pathOrUrl.trimmed();
    const QUrl url(trimmed);
    const QString localPath = url.isLocalFile() ? url.toLocalFile() : trimmed;
    if (localPath.isEmpty()) {
        setError(tr("Ruta de archivo inválida."));
        return;
    }
    const QString suffix = QFileInfo(localPath).suffix().toLower();
    if (suffix != QStringLiteral("pdf") && suffix != QStringLiteral("epub")) {
        setError(tr("Formato no soportado. Solo se admiten archivos PDF o EPUB."));
        return;
    }
    if (!m_ready)
        return;
    importBook(localPath);
}

void Controller::importBook(const QString &path) {
    QFile file(path);
    if (!file.open(QIODevice::ReadOnly)) {
        setError(tr("No se pudo leer el archivo seleccionado."));
        return;
    }
    const QByteArray data = file.readAll();
    file.close();
    const QString name = QFileInfo(path).fileName();
    QNetworkRequest request(m_base.resolved(QUrl(QStringLiteral("/import"))));
    request.setTransferTimeout(15000);
    request.setRawHeader("Origin", m_base.toString().toUtf8());
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/octet-stream"));
    request.setRawHeader("X-Book-Name", QUrl::toPercentEncoding(name));
    QNetworkReply *reply = m_network->post(request, data);
    connect(reply, &QNetworkReply::finished, this, [this, reply] {
        reply->deleteLater();
        if (!m_ready)
            return;
        const auto response = QJsonDocument::fromJson(reply->isOpen() ? reply->readAll() : QByteArray()).object();
        if (reply->error() != QNetworkReply::NoError) {
            const auto detail = response.value(QStringLiteral("error")).toString();
            setError(detail.isEmpty() ? tr("No se pudo importar el libro.") : detail);
            return;
        }
        const QString id = response.value(QStringLiteral("id")).toString();
        if (id.isEmpty()) {
            setError(tr("El servicio no devolvió el libro importado."));
            return;
        }
        setError({});
        refreshLibrary();
        openBook(id);
    });
}

void Controller::clearPageCaches() {
    if (m_pageBlocksReply) {
        QNetworkReply *stale = m_pageBlocksReply;
        m_pageBlocksReply = nullptr;
        stale->abort();
    }
    m_pageBlocksCache.clear();
    m_inflightPageBlocks.clear();
    m_pageBlocks.clear();
    m_pageBlocksPage = 0;
    m_pageText.clear();
    m_blockSpans.clear();
    m_activeFragmentStart = -1;
    m_activeFragmentEnd = -1;
    m_activeFragmentDocPos = 0;
    m_pageWordsCache.clear();
    m_inflightPageWords.clear();
    emit pageBlocksChanged();
    emit activeFragmentRangeChanged();
    emit pageWordsChanged();
}

QVariantList Controller::fallbackBlocksForPage(int pageNum) const {
    QVariantList blocks;
    if (m_parts.isEmpty())
        return blocks;
    const int targetPage = pageNum > 0 ? pageNum : 1;
    for (int i = 0; i < m_parts.size(); ++i) {
        const QVariantMap part = m_parts.at(i).toMap();
        const int p = part.value(QStringLiteral("page")).toInt();
        const int partPage = p > 0 ? p : 1;
        if (partPage != targetPage)
            continue;
        const QString partText = part.value(QStringLiteral("text")).toString();
        if (partText.trimmed().isEmpty())
            continue;
        QString bType = part.value(QStringLiteral("block_type")).toString();
        if (bType.isEmpty())
            bType = QStringLiteral("p");
        blocks.append(QVariantMap{
            {QStringLiteral("type"), bType},
            {QStringLiteral("text"), partText},
            {QStringLiteral("fragment_idx"), i}
        });
    }
    if (blocks.isEmpty() && m_position >= 0 && m_position < m_parts.size()) {
        const QVariantMap part = m_parts.at(m_position).toMap();
        const QString partText = part.value(QStringLiteral("text")).toString();
        if (!partText.isEmpty()) {
            blocks.append(QVariantMap{
                {QStringLiteral("type"), QStringLiteral("p")},
                {QStringLiteral("text"), partText},
                {QStringLiteral("fragment_idx"), m_position}
            });
        }
    }
    return blocks;
}

void Controller::refreshPageBlocks(int pageNum) {
    if (m_parts.isEmpty()) {
        m_pageBlocks.clear();
        m_pageBlocksPage = 0;
        rebuildPageTextAndRange();
        return;
    }
    const int targetPage = pageNum > 0 ? pageNum : 1;
    if (m_pageBlocksCache.contains(targetPage)) {
        m_pageBlocks = m_pageBlocksCache.value(targetPage);
        m_pageBlocksPage = targetPage;
        rebuildPageTextAndRange();
        return;
    }

    // Immediate fallback from loaded parts so the full page renders with zero delay.
    m_pageBlocks = fallbackBlocksForPage(targetPage);
    m_pageBlocksPage = targetPage;
    rebuildPageTextAndRange();

    if (!m_ready || m_bookId.isEmpty() || m_inflightPageBlocks.contains(targetPage))
        return;
    const QString book = m_bookId;
    m_inflightPageBlocks.insert(targetPage);
    const QString path = QStringLiteral("/books/%1/page/%2/blocks")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(book)))
        .arg(targetPage);
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(request);
    if (m_pageBlocksReply) {
        QNetworkReply *stale = m_pageBlocksReply;
        m_pageBlocksReply = nullptr;
        stale->abort();
    }
    m_pageBlocksReply = reply;
    connect(reply, &QNetworkReply::finished, this, [this, reply, book, targetPage] {
        reply->deleteLater();
        if (m_pageBlocksReply == reply)
            m_pageBlocksReply = nullptr;
        if (!m_ready || book != m_bookId)
            return;
        m_inflightPageBlocks.remove(targetPage);
        if (reply->error() != QNetworkReply::NoError)
            return;
        const QJsonDocument doc = QJsonDocument::fromJson(reply->readAll());
        const QJsonArray arr = doc.isArray()
            ? doc.array()
            : doc.object().value(QStringLiteral("blocks")).toArray();
        if (arr.isEmpty())
            return;
        QVariantList loaded;
        loaded.reserve(arr.size());
        for (const QJsonValue &entry : arr) {
            if (!entry.isObject())
                continue;
            const QJsonObject obj = entry.toObject();
            const QString bText = obj.value(QStringLiteral("text")).toString();
            if (bText.trimmed().isEmpty())
                continue;
            QString bType = obj.value(QStringLiteral("type")).toString();
            if (bType.isEmpty())
                bType = obj.value(QStringLiteral("kind")).toString();
            if (bType.isEmpty())
                bType = obj.value(QStringLiteral("block_type")).toString();
            if (bType.isEmpty())
                bType = QStringLiteral("p");
            int fragIdx = -1;
            if (obj.contains(QStringLiteral("fragment_idx")))
                fragIdx = obj.value(QStringLiteral("fragment_idx")).toInt(-1);
            else if (obj.contains(QStringLiteral("idx")))
                fragIdx = obj.value(QStringLiteral("idx")).toInt(-1);
            else if (obj.contains(QStringLiteral("position")))
                fragIdx = obj.value(QStringLiteral("position")).toInt(-1);
            else if (obj.contains(QStringLiteral("index")))
                fragIdx = obj.value(QStringLiteral("index")).toInt(-1);
            const int level = obj.value(QStringLiteral("level")).toInt(
                obj.value(QStringLiteral("heading_level")).toInt(0));
            QVariantMap block{
                {QStringLiteral("type"), bType.toLower()},
                {QStringLiteral("text"), bText},
                {QStringLiteral("fragment_idx"), fragIdx}
            };
            if (level > 0)
                block.insert(QStringLiteral("level"), level);
            loaded.append(block);
        }
        if (loaded.isEmpty())
            return;
        m_pageBlocksCache.insert(targetPage, loaded);
        if (page() == targetPage || (page() <= 0 && targetPage == 1)) {
            m_pageBlocks = loaded;
            m_pageBlocksPage = targetPage;
            rebuildPageTextAndRange();
        }
    });
}

void Controller::rebuildPageTextAndRange() {
    QString assembled;
    QList<BlockSpan> spans;
    spans.reserve(m_pageBlocks.size());
    int docOffset = 0;
    for (int i = 0; i < m_pageBlocks.size(); ++i) {
        const QVariantMap block = m_pageBlocks.at(i).toMap();
        const QString bText = block.value(QStringLiteral("text")).toString();
        if (!assembled.isEmpty())
            assembled += QStringLiteral("\n\n");
        const int start = assembled.size();
        assembled += bText;
        const int end = assembled.size();
        const int docStart = docOffset;
        const int docEnd = docOffset + bText.size();
        docOffset = docEnd + 1;
        bool okIdx = false;
        const int fragIdx = block.value(QStringLiteral("fragment_idx")).toInt(&okIdx);
        spans.append(BlockSpan{start, end, docStart, docEnd, okIdx ? fragIdx : -1});
    }

    int activeStart = -1;
    int activeEnd = -1;
    int activeDocPos = 0;
    const QString frag = text();
    const QString trimmedFrag = frag.trimmed();

    if (!trimmedFrag.isEmpty() && !assembled.isEmpty()) {
        // 1. Prefer an explicit block mapped to m_position.
        for (const BlockSpan &span : spans) {
            if (span.fragmentIdx == m_position) {
                const QString slice = assembled.mid(span.start, span.end - span.start);
                const int local = slice.indexOf(trimmedFrag);
                if (local >= 0) {
                    activeStart = span.start + local;
                    activeEnd = activeStart + trimmedFrag.size();
                    activeDocPos = span.docStart + local;
                } else {
                    activeStart = span.start;
                    activeEnd = span.end;
                    activeDocPos = span.docStart;
                }
                break;
            }
        }
        // 2. Fallback: sequential match across parts on the same page so duplicate
        // sentences still highlight the exact occurrence belonging to m_position.
        if (activeStart < 0) {
            const int curPage = page() > 0 ? page() : 1;
            int searchFrom = 0;
            for (int i = 0; i < m_parts.size(); ++i) {
                const QVariantMap part = m_parts.at(i).toMap();
                const int p = part.value(QStringLiteral("page")).toInt();
                if ((p > 0 ? p : 1) != curPage)
                    continue;
                const QString pText = part.value(QStringLiteral("text")).toString().trimmed();
                if (pText.isEmpty())
                    continue;
                const int found = assembled.indexOf(pText, searchFrom);
                if (found >= 0) {
                    if (i == m_position) {
                        activeStart = found;
                        activeEnd = found + pText.size();
                        break;
                    }
                    searchFrom = found + pText.size();
                } else if (i == m_position) {
                    break;
                }
            }
        }
        // 3. Final fallback: first occurrence (exact, then case-insensitive).
        if (activeStart < 0) {
            int found = assembled.indexOf(trimmedFrag);
            if (found < 0)
                found = assembled.indexOf(trimmedFrag, 0, Qt::CaseInsensitive);
            if (found >= 0) {
                activeStart = found;
                activeEnd = found + trimmedFrag.size();
            }
        }
        // Compute doc offset from character range if not already set from span.
        if (activeStart >= 0 && activeDocPos == 0) {
            for (const BlockSpan &span : spans) {
                if (activeStart >= span.start && activeStart <= span.end) {
                    activeDocPos = span.docStart + (activeStart - span.start);
                    break;
                }
            }
        }
    }

    const bool textChangedFlag = (m_pageText != assembled);
    const bool rangeChangedFlag = (m_activeFragmentStart != activeStart
                                   || m_activeFragmentEnd != activeEnd
                                   || m_activeFragmentDocPos != activeDocPos);
    m_blockSpans = std::move(spans);
    m_pageText = assembled;
    m_activeFragmentStart = activeStart;
    m_activeFragmentEnd = activeEnd;
    m_activeFragmentDocPos = activeDocPos;
    // Always emit pageBlocksChanged so QML refreshes rich text even if raw text matched.
    emit pageBlocksChanged();
    if (textChangedFlag || rangeChangedFlag)
        emit activeFragmentRangeChanged();
}

QString Controller::pageRichText(const QString &textColor, const QString &highlightBg, const QString &mutedColor) const {
    if (m_pageBlocks.isEmpty())
        return {};
    const QString safeText = (textColor.isEmpty() ? QStringLiteral("#eaeaea") : textColor).toHtmlEscaped();
    const QString safeHighlight = (highlightBg.isEmpty() ? QStringLiteral("#3a4a63") : highlightBg).toHtmlEscaped();
    const QString safeMuted = (mutedColor.isEmpty() ? (textColor.isEmpty() ? QStringLiteral("#eaeaea") : textColor) : mutedColor).toHtmlEscaped();

    const QColor textCol(textColor.isEmpty() ? QStringLiteral("#eaeaea") : textColor);
    const bool darkTheme = !textCol.isValid() || textCol.lightness() > 128;

    auto annBgFor = [darkTheme](const QString &colorName, bool hasNote) -> QString {
        if (darkTheme) {
            if (colorName == QStringLiteral("cyan"))
                return hasNote ? QStringLiteral("#155866") : QStringLiteral("#1c404a");
            if (colorName == QStringLiteral("pink"))
                return hasNote ? QStringLiteral("#6b264a") : QStringLiteral("#4a2538");
            if (colorName == QStringLiteral("green"))
                return hasNote ? QStringLiteral("#1f592c") : QStringLiteral("#224229");
            if (colorName == QStringLiteral("orange"))
                return hasNote ? QStringLiteral("#6e3e16") : QStringLiteral("#4f321b");
            return hasNote ? QStringLiteral("#6b5919") : QStringLiteral("#4d431e"); // yellow (default)
        }
        if (colorName == QStringLiteral("cyan"))
            return hasNote ? QStringLiteral("#99e3e8") : QStringLiteral("#ccf2f4");
        if (colorName == QStringLiteral("pink"))
            return hasNote ? QStringLiteral("#ffadc9") : QStringLiteral("#ffd6e7");
        if (colorName == QStringLiteral("green"))
            return hasNote ? QStringLiteral("#a3e4b5") : QStringLiteral("#d4f4dd");
        if (colorName == QStringLiteral("orange"))
            return hasNote ? QStringLiteral("#ffc470") : QStringLiteral("#ffe0b2");
        return hasNote ? QStringLiteral("#ffe066") : QStringLiteral("#fff3b0"); // yellow (default)
    };

    auto findQuoteMatch = [](const QString &haystack, const QString &needle) -> QPair<int, int> {
        if (needle.isEmpty() || haystack.isEmpty())
            return {-1, 0};
        int idx = haystack.indexOf(needle);
        if (idx >= 0)
            return {idx, int(needle.size())};
        idx = haystack.indexOf(needle, 0, Qt::CaseInsensitive);
        if (idx >= 0)
            return {idx, int(needle.size())};
        QString normHay;
        QList<int> normToOrigStart;
        QList<int> normToOrigEnd;
        normHay.reserve(haystack.size());
        bool prevSpace = false;
        for (int i = 0; i < haystack.size(); ++i) {
            const QChar c = haystack.at(i);
            if (c.isSpace()) {
                if (!normHay.isEmpty() && !prevSpace) {
                    normHay.append(QLatin1Char(' '));
                    normToOrigStart.append(i);
                    normToOrigEnd.append(i + 1);
                    prevSpace = true;
                } else if (prevSpace && !normToOrigEnd.isEmpty()) {
                    normToOrigEnd.last() = i + 1;
                }
            } else {
                normHay.append(c.toLower());
                normToOrigStart.append(i);
                normToOrigEnd.append(i + 1);
                prevSpace = false;
            }
        }
        const QString normNeedle = needle.simplified().toLower();
        if (normNeedle.isEmpty())
            return {-1, 0};
        const int nIdx = normHay.indexOf(normNeedle);
        if (nIdx < 0)
            return {-1, 0};
        const int nEnd = nIdx + int(normNeedle.size()) - 1;
        if (nIdx >= normToOrigStart.size() || nEnd >= normToOrigEnd.size())
            return {-1, 0};
        const int origStart = normToOrigStart.at(nIdx);
        const int origEnd = normToOrigEnd.at(nEnd);
        return {origStart, origEnd - origStart};
    };

    const int currentPage = page();
    struct PageAnn {
        QString id;
        QString quote;
        QString note;
        QString color;
    };
    QList<PageAnn> pageAnns;
    for (const QVariant &v : m_annotations) {
        const QVariantMap map = v.toMap();
        const int rawPage = map.value(QStringLiteral("page")).toInt();
        const int annPage = rawPage > 0 ? rawPage : 1;
        if (annPage != currentPage)
            continue;
        const QString quote = map.value(QStringLiteral("quote")).toString().trimmed();
        if (quote.isEmpty())
            continue;
        PageAnn pa;
        pa.id = map.value(QStringLiteral("id")).toString();
        pa.quote = quote;
        pa.note = map.value(QStringLiteral("note")).toString().trimmed();
        pa.color = map.value(QStringLiteral("color")).toString().toLower();
        pageAnns.append(pa);
    }

    struct MatchedAnn {
        int start = 0;
        int end = 0;
        int annIdx = 0;
    };

    QList<QList<MatchedAnn>> blockMatches(m_pageBlocks.size());
    for (int a = 0; a < pageAnns.size(); ++a) {
        const QString &quote = pageAnns.at(a).quote;
        bool matchedAnyBlock = false;
        for (int i = 0; i < m_pageBlocks.size(); ++i) {
            const QString bText = m_pageBlocks.at(i).toMap().value(QStringLiteral("text")).toString();
            const auto match = findQuoteMatch(bText, quote);
            if (match.first >= 0 && match.second > 0) {
                const int mStart = qBound(0, match.first, int(bText.size()));
                const int mEnd = qBound(mStart, match.first + match.second, int(bText.size()));
                if (mEnd > mStart) {
                    blockMatches[i].append({mStart, mEnd, a});
                    matchedAnyBlock = true;
                }
            }
        }
        if (!matchedAnyBlock && !m_pageText.isEmpty()) {
            const auto fullMatch = findQuoteMatch(m_pageText, quote);
            if (fullMatch.first >= 0 && fullMatch.second > 0) {
                const int pStart = fullMatch.first;
                const int pEnd = pStart + fullMatch.second;
                for (int i = 0; i < m_pageBlocks.size() && i < m_blockSpans.size(); ++i) {
                    const BlockSpan &span = m_blockSpans.at(i);
                    const int oStart = qMax(pStart, span.start);
                    const int oEnd = qMin(pEnd, span.end);
                    if (oEnd > oStart) {
                        const QString bText = m_pageBlocks.at(i).toMap().value(QStringLiteral("text")).toString();
                        const int mStart = qBound(0, oStart - span.start, int(bText.size()));
                        const int mEnd = qBound(mStart, oEnd - span.start, int(bText.size()));
                        if (mEnd > mStart) {
                            blockMatches[i].append({mStart, mEnd, a});
                            matchedAnyBlock = true;
                        }
                    }
                }
            }
        }
    }

    QString html;
    html.reserve(m_pageText.size() + 512);
    html += QStringLiteral("<div style=\"color:%1;\">").arg(safeText);

    for (int i = 0; i < m_pageBlocks.size(); ++i) {
        const QVariantMap block = m_pageBlocks.at(i).toMap();
        const QString bType = block.value(QStringLiteral("type")).toString().toLower();
        const QString bText = block.value(QStringLiteral("text")).toString();
        const int level = block.value(QStringLiteral("level")).toInt();
        const BlockSpan span = (i < m_blockSpans.size()) ? m_blockSpans.at(i) : BlockSpan{};

        const bool hasOverlap = (m_activeFragmentStart >= 0 && m_activeFragmentEnd > m_activeFragmentStart
                                 && m_activeFragmentStart < span.end && m_activeFragmentEnd > span.start);
        const int localStart = hasOverlap ? qMax(0, m_activeFragmentStart - span.start) : -1;
        const int localEnd = hasOverlap ? qMin(int(bText.size()), m_activeFragmentEnd - span.start) : -1;

        const QList<MatchedAnn> &matched = blockMatches.at(i);

        QString inner;
        if (matched.isEmpty()) {
            if (hasOverlap) {
                const QString before = bText.left(localStart).toHtmlEscaped();
                const QString active = bText.mid(localStart, localEnd - localStart).toHtmlEscaped();
                const QString after = bText.mid(localEnd).toHtmlEscaped();
                inner = before
                    + QStringLiteral("<span style=\"background-color:%1;\">").arg(safeHighlight)
                    + active
                    + QStringLiteral("</span>")
                    + after;
            } else {
                inner = bText.toHtmlEscaped();
            }
            inner.replace(QLatin1Char('\n'), QStringLiteral("<br/>"));
        } else {
            QList<int> bounds;
            bounds.reserve(2 + (hasOverlap ? 2 : 0) + matched.size() * 2);
            bounds.append(0);
            bounds.append(int(bText.size()));
            if (hasOverlap) {
                bounds.append(localStart);
                bounds.append(localEnd);
            }
            for (const MatchedAnn &m : matched) {
                bounds.append(m.start);
                bounds.append(m.end);
            }
            std::sort(bounds.begin(), bounds.end());
            bounds.erase(std::unique(bounds.begin(), bounds.end()), bounds.end());

            for (int b = 0; b + 1 < bounds.size(); ++b) {
                const int segStart = bounds.at(b);
                const int segEnd = bounds.at(b + 1);
                if (segEnd <= segStart)
                    continue;
                QString segHtml = bText.mid(segStart, segEnd - segStart).toHtmlEscaped();
                segHtml.replace(QLatin1Char('\n'), QStringLiteral("<br/>"));

                const bool isActive = hasOverlap && segStart >= localStart && segEnd <= localEnd;
                int annMatchIdx = -1;
                for (const MatchedAnn &m : matched) {
                    if (segStart >= m.start && segEnd <= m.end) {
                        annMatchIdx = m.annIdx;
                        break;
                    }
                }
                if (annMatchIdx >= 0) {
                    const PageAnn &pa = pageAnns.at(annMatchIdx);
                    const QString escapedId = pa.id.toHtmlEscaped();
                    const bool hasNote = !pa.note.isEmpty();
                    const QString bg = isActive ? safeHighlight : annBgFor(pa.color, hasNote);
                    const QString textDec = hasNote ? QStringLiteral("underline") : QStringLiteral("none");
                    inner += QStringLiteral("<a href=\"ann:%1\" style=\"text-decoration:%2;color:%3;background-color:%4;\">%5</a>")
                                 .arg(escapedId, textDec, safeText, bg, segHtml);
                } else if (isActive) {
                    inner += QStringLiteral("<span style=\"background-color:%1;\">%2</span>")
                                 .arg(safeHighlight, segHtml);
                } else {
                    inner += segHtml;
                }
            }
        }

        if (bType == QStringLiteral("heading") || bType == QStringLiteral("title")
            || bType == QStringLiteral("h1") || bType == QStringLiteral("h2")
            || bType == QStringLiteral("h3") || bType == QStringLiteral("h4")) {
            const int effLevel = level > 0 ? level
                : (bType == QStringLiteral("h1") || bType == QStringLiteral("title") ? 1
                   : (bType == QStringLiteral("h3") ? 3 : 2));
            const QString tag = effLevel <= 1 ? QStringLiteral("h2")
                : (effLevel == 2 ? QStringLiteral("h3") : QStringLiteral("h4"));
            html += QStringLiteral("<%1 style=\"margin-top:12px;margin-bottom:8px;font-weight:bold;\">%2</%1>")
                        .arg(tag, inner);
        } else if (bType == QStringLiteral("quote") || bType == QStringLiteral("blockquote")) {
            html += QStringLiteral("<p style=\"margin-left:18px;margin-top:8px;margin-bottom:10px;font-style:italic;color:%1;\">%2</p>")
                        .arg(safeMuted, inner);
        } else if (bType == QStringLiteral("table")) {
            html += QStringLiteral("<p style=\"margin-top:10px;margin-bottom:10px;font-family:monospace;color:%1;\">%2</p>")
                        .arg(safeMuted, inner);
        } else if (bType == QStringLiteral("code") || bType == QStringLiteral("pre")) {
            html += QStringLiteral("<p style=\"margin-top:8px;margin-bottom:10px;font-family:monospace;\">%1</p>")
                        .arg(inner);
        } else if (bType == QStringLiteral("list") || bType == QStringLiteral("li")) {
            html += QStringLiteral("<p style=\"margin-left:14px;margin-top:2px;margin-bottom:6px;\">&bull; %1</p>")
                        .arg(inner);
        } else {
            html += QStringLiteral("<p style=\"margin-top:0px;margin-bottom:14px;\">%1</p>").arg(inner);
        }
    }
    html += QStringLiteral("</div>");
    return html;
}

void Controller::ensurePageWords(int pageNum) {
    fetchPageWords(pageNum);
}

void Controller::fetchVisiblePageWords() {
    if (!m_ready || m_bookId.isEmpty() || m_format != QStringLiteral("pdf") || m_textView)
        return;
    const int cur = page();
    if (m_spreadMode && m_pages > 1) {
        const int spreadLeft = (cur <= 1) ? 1 : ((cur % 2 == 0) ? cur : cur - 1);
        fetchPageWords(spreadLeft);
        if (cur > 1 && spreadLeft + 1 <= m_pages)
            fetchPageWords(spreadLeft + 1);
    } else {
        fetchPageWords(cur);
    }
}

void Controller::fetchPageWords(int pageNum) {
    if (!m_ready || m_bookId.isEmpty() || m_format != QStringLiteral("pdf"))
        return;
    const int targetPage = pageNum > 0 ? pageNum : 1;
    if (m_pageWordsCache.contains(targetPage)) {
        emit pageWordsChanged();
        return;
    }
    if (m_inflightPageWords.contains(targetPage))
        return;
    const QString book = m_bookId;
    const bool crop = m_autocrop;
    m_inflightPageWords.insert(targetPage);
    const QString path = QStringLiteral("/books/%1/page/%2/words%3")
        .arg(QString::fromLatin1(QUrl::toPercentEncoding(book)))
        .arg(targetPage)
        .arg(crop ? QStringLiteral("?crop=1") : QString());
    QNetworkRequest request(m_base.resolved(QUrl(path)));
    request.setTransferTimeout(15000);
    QNetworkReply *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply, book, targetPage, crop] {
        reply->deleteLater();
        if (book == m_bookId && crop == m_autocrop)
            m_inflightPageWords.remove(targetPage);
        if (!m_ready || book != m_bookId || crop != m_autocrop)
            return;
        if (reply->error() != QNetworkReply::NoError)
            return;
        const QJsonObject obj = QJsonDocument::fromJson(reply->readAll()).object();
        const QJsonArray words = obj.value(QStringLiteral("words")).toArray();
        if (words.isEmpty())
            return;
        QVariantMap layout = obj.toVariantMap();
        m_pageWordsCache.insert(targetPage, layout);
        emit pageWordsChanged();
    });
}
