#include <QAccessible>
#include <QColor>
#include <QBuffer>
#include <QCryptographicHash>
#include <QDir>
#include <QElapsedTimer>
#include <QFile>
#include <QFileInfo>
#include <QFont>
#include <QHostAddress>
#include <QImage>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QMap>
#include <QProcess>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QQuickItem>
#include <QQuickStyle>
#include <QQuickWindow>
#include <QTcpServer>
#include <QTcpSocket>
#include <QTemporaryDir>
#include <QSettings>
#include <QStandardPaths>
#include <QTimer>
#include <QtTest>

#include <functional>
#include <algorithm>
#include <memory>

#include "controller.h"
#include "filepicker.h"
#include "pageimageprovider.h"
#include "theme.h"
#include "voicecommand.h"
#include "voiceinput.h"

namespace {

QStringList qmlWarnings;

void messageHandler(QtMsgType type, const QMessageLogContext &, const QString &message) {
    if (type == QtWarningMsg || type == QtCriticalMsg)
        qmlWarnings << message;
    fprintf(stderr, "%s\n", qPrintable(message));
}

bool write(const QString &path, const QByteArray &contents) {
    QFile file(path);
    return file.open(QIODevice::WriteOnly) && file.write(contents) == contents.size();
}

// A stand-in for app.py that only prints its readiness line. A script that
// prints nothing lets the readiness timeout be tested.
QString startScript(const QString &directory, const QString &line, bool exitAfter = false) {
    const QString path = directory + "/service";
    QByteArray script = "#!/bin/sh\n";
    if (!line.isEmpty())
        script += "printf '%s\\n' '" + line.toUtf8() + "'\n";
    script += exitAfter ? "exit 0\n" : "exec sleep 30\n";
    if (!write(path, script))
        return {};
    QFile::setPermissions(path, QFile::ReadOwner | QFile::WriteOwner | QFile::ExeOwner);
    return path;
}

QJsonObject demoBook() {
    return QJsonObject{
        {QStringLiteral("id"), QStringLiteral("demo")},
        {QStringLiteral("title"), QStringLiteral("Muestra sintética")},
        {QStringLiteral("kind"), QStringLiteral("demo")},
        {QStringLiteral("pages"), 2},
        {QStringLiteral("position"), 0},
        {QStringLiteral("parts"),
         QJsonArray{
             QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Primera frase de prueba.")}},
             QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Segunda frase de prueba.")}},
             QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Tercera frase de prueba.")}},
         }},
    };
}

// A one-fragment catalog book used by the voice-command tests.
QJsonObject syntheticBook(const QString &id, const QString &title,
                          const QString &kind = QStringLiteral("pdf")) {
    return QJsonObject{
        {QStringLiteral("id"), id},
        {QStringLiteral("title"), title},
        {QStringLiteral("kind"), kind},
        {QStringLiteral("pages"), 1},
        {QStringLiteral("position"), 0},
        {QStringLiteral("parts"),
         QJsonArray{QJsonObject{{QStringLiteral("page"), 1},
                                {QStringLiteral("text"), title + QStringLiteral(" texto.")}}}},
    };
}

// The smallest HTTP service that answers like app.py does: the sample book,
// and /speak with a RIFF stand-in that carries the text it was asked to say.
class FakeService {
public:
    FakeService() {
        catalog.append(QJsonObject{{QStringLiteral("id"), QStringLiteral("demo")},
                                   {QStringLiteral("title"), QStringLiteral("Muestra sintética")},
                                   {QStringLiteral("kind"), QStringLiteral("demo")}});
        QObject::connect(&m_server, &QTcpServer::newConnection, &m_server, [this] { accept(); });
    }

    bool listen() { return m_server.listen(QHostAddress::LocalHost, 0); }
    QString url() const { return QStringLiteral("http://127.0.0.1:%1").arg(m_server.serverPort()); }

    void addBook(const QJsonObject &book) {
        const QString id = book.value(QStringLiteral("id")).toString();
        catalog.append(QJsonObject{{QStringLiteral("id"), id},
                                   {QStringLiteral("title"), book.value(QStringLiteral("title"))},
                                   {QStringLiteral("kind"), book.value(QStringLiteral("kind"))}});
        extraBooks.insert(id, QJsonDocument(book).toJson(QJsonDocument::Compact));
    }

    QByteArray book = QJsonDocument(demoBook()).toJson(QJsonDocument::Compact);
    QJsonArray catalog;
    QMap<QString, QByteArray> extraBooks;
    int delayMs = 0;
    int speechRequests = 0;
    QStringList spokenTexts;
    int narrationDelayMs = 0;
    QList<int> prefetched;
    QList<int> storedNarration;
    QList<int> locatedPositions;
    QMap<int, int> locateDelaysMs;
    QMap<int, QByteArray> locatePayloads;
    bool rejectSpeech = false;
    bool rejectQuestion = false;
    int progressPosition = -1;
    int questionRequests = 0;
    int booksRequests = 0;
    int booksDelayMs = 0;
    QByteArray lastOrigin;
    QString lastQuestion;
    QString lastQuestionModel;

    bool wakeAvailable = true;
    QByteArray wakeAnswer = R"({"wake":false})";
    int wakeRequests = 0;
    int wakeStops = 0;
    int wakeDelayMs = 0;
    QByteArray lastWakeBody;
    int configRequests = 0;
    int configPosts = 0;
    double lastPostedSpeed = 0.0;
    int pcmTranscriptions = 0;
    int pcmDelayMs = 0;
    QString pcmText = QStringLiteral("¿Qué es esto?");
    QByteArray askPayload = R"({"answer":"Respuesta sintética."})";
    QJsonArray annotationsList;
    QJsonArray tocList;
    QJsonArray searchHits;
    QJsonArray devicesList;
    QJsonArray memoryHits;
    QString lastSearchQuery;
    QList<int> requestedPages;
    int nextAnnotationId = 1;
    int annotationsPosts = 0;
    QByteArray lastAnnotationPostBody;
    int annotationsPatches = 0;
    int annotationsDeletes = 0;
    QMap<int, QJsonArray> pageBlocksMap;
    QMap<int, QJsonObject> pageWordsMap;
    QByteArray tableSummaryPayload = R"({"summary":"Resumen breve de la tabla."})";
    bool rejectTableSummary = false;
    bool rejectNarration = false;
    int tableSummaryRequests = 0;
    QByteArray lastTableSummaryBody;
    bool rejectAnnotationPatch = false;
    QByteArray lastAnnotationPatchBody;
    QByteArray lastAnnotationPatchPath;
    QByteArray statsGetPayload = R"({"streak_days":0,"today_seconds":0,"total_books":0,"daily":[]})";
    int statsPosts = 0;
    QJsonObject lastStatsPayload;
    int importPosts = 0;
    QByteArray lastImportName;
    QByteArray backupZipPayload = "PK\x03\x04mock-backup-zip-bytes";
    int backupGetRequests = 0;
    QByteArray lastBackupPath;
    int restorePostRequests = 0;
    int restoreDelayMs = 0;
    int bookDetailRequests = 0;
    bool hideDemoBook = false;
    QByteArray lastRestoreContentType;
    QByteArray lastRestoreBody;
    bool rejectRestore = false;

    bool includeOtherBook = false;
    QByteArray otherBook = QJsonDocument(QJsonObject{
        {QStringLiteral("id"), QStringLiteral("other")},
        {QStringLiteral("title"), QStringLiteral("Otro libro")},
        {QStringLiteral("kind"), QStringLiteral("demo")},
        {QStringLiteral("pages"), 1},
        {QStringLiteral("position"), 0},
        {QStringLiteral("parts"), QJsonArray{
             QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Otro texto.")}}}},
    }).toJson(QJsonDocument::Compact);

private:
    static QByteArray header(const QByteArray &head, const QByteArray &name) {
        for (const QByteArray &line : head.split('\n')) {
            const QByteArray trimmed = line.trimmed();
            if (trimmed.toLower().startsWith(name.toLower() + ':'))
                return trimmed.mid(name.size() + 1).trimmed();
        }
        return {};
    }

    static int contentLength(const QByteArray &head) { return header(head, "content-length").toInt(); }

    void accept() {
        while (QTcpSocket *socket = m_server.nextPendingConnection()) {
            auto buffer = std::make_shared<QByteArray>();
            QObject::connect(socket, &QTcpSocket::readyRead, socket, [this, socket, buffer] {
                *buffer += socket->readAll();
                const int headEnd = buffer->indexOf("\r\n\r\n");
                if (headEnd < 0)
                    return;
                const QByteArray head = buffer->left(headEnd);
                const int length = contentLength(head);
                if (buffer->size() < headEnd + 4 + length)
                    return;
                respond(socket, head, buffer->mid(headEnd + 4, length));
                buffer->clear();
            });
            QObject::connect(socket, &QTcpSocket::disconnected, socket, &QObject::deleteLater);
        }
    }

    void respond(QTcpSocket *socket, const QByteArray &head, const QByteArray &body) {
        const QByteArray method = head.split('\n').value(0).split(' ').value(0);
        const QByteArray path = head.split('\n').value(0).split(' ').value(1);
        QByteArray payload;
        QByteArray type = "application/json";
        QByteArray status = "200 OK";
        if (path == "/books") {
            ++booksRequests;
            payload = QJsonDocument(catalog).toJson(QJsonDocument::Compact);
        } else if (path.contains("/annotations/export.md")) {
            payload = "# Notas\n\n> Primera frase\n";
            type = "text/markdown";
        } else if (path.contains("/annotations")) {
            if (method == "POST") {
                ++annotationsPosts;
                lastAnnotationPostBody = body;
                QJsonObject item = QJsonDocument::fromJson(body).object();
                item.insert(QStringLiteral("id"), QStringLiteral("ann-%1").arg(nextAnnotationId++));
                item.insert(QStringLiteral("rect_json"),
                            QStringLiteral("{\"locatable\":true,\"x\":20,\"y\":30,\"width\":120,\"height\":40,\"imageWidth\":1160,\"imageHeight\":1500}"));
                annotationsList.append(item);
                payload = QJsonDocument(item).toJson(QJsonDocument::Compact);
                status = "201 Created";
            } else if (method == "PATCH") {
                ++annotationsPatches;
                lastAnnotationPatchPath = path;
                lastAnnotationPatchBody = body;
                if (rejectAnnotationPatch) {
                    payload = R"({"error":"patch failed"})";
                    status = "500 Internal Server Error";
                } else {
                    const QString patchId = QString::fromUtf8(path.split('/').last());
                    const QJsonObject patch = QJsonDocument::fromJson(body).object();
                    QJsonObject updatedObj;
                    QJsonArray replaced;
                    for (const QJsonValue &v : annotationsList) {
                        QJsonObject obj = v.toObject();
                        if (obj.value(QStringLiteral("id")).toString() == patchId) {
                            if (patch.contains(QStringLiteral("note")))
                                obj.insert(QStringLiteral("note"), patch.value(QStringLiteral("note")));
                            if (patch.contains(QStringLiteral("color")))
                                obj.insert(QStringLiteral("color"), patch.value(QStringLiteral("color")));
                            if (patch.contains(QStringLiteral("quote")))
                                obj.insert(QStringLiteral("quote"), patch.value(QStringLiteral("quote")));
                            updatedObj = obj;
                        }
                        replaced.append(obj);
                    }
                    annotationsList = replaced;
                    payload = QJsonDocument(updatedObj).toJson(QJsonDocument::Compact);
                }
            } else if (method == "DELETE") {
                ++annotationsDeletes;
                const QString delId = QString::fromUtf8(path.split('/').last());
                QJsonArray kept;
                for (const QJsonValue &v : annotationsList)
                    if (v.toObject().value(QStringLiteral("id")).toString() != delId)
                        kept.append(v);
                annotationsList = kept;
                payload = R"({"ok":true})";
            } else {
                payload = QJsonDocument(QJsonObject{
                    {QStringLiteral("annotations"), annotationsList}
                }).toJson(QJsonDocument::Compact);
            }
        } else if (path.endsWith("/toc")) {
            payload = QJsonDocument(QJsonObject{
                {QStringLiteral("toc"), tocList}
            }).toJson(QJsonDocument::Compact);
        } else if (path.startsWith("/search")) {
            const int qIdx = path.indexOf('?');
            if (qIdx >= 0)
                lastSearchQuery = QUrl::fromPercentEncoding(path.mid(qIdx + 1));
            payload = QJsonDocument(QJsonObject{
                {QStringLiteral("results"), searchHits}
            }).toJson(QJsonDocument::Compact);
        } else if (path.startsWith("/books/") && path.endsWith("/cover")) {
            QImage image(1, 1, QImage::Format_ARGB32);
            image.fill(QColor(QStringLiteral("#336699")));
            QBuffer buffer(&payload);
            buffer.open(QIODevice::WriteOnly);
            image.save(&buffer, "PNG");
            type = "image/png";
        } else if (path.endsWith("/table-summary") && method == "POST") {
            ++tableSummaryRequests;
            lastTableSummaryBody = body;
            if (rejectTableSummary) {
                payload = R"({"error":"summary unavailable"})";
                status = "500 Internal Server Error";
            } else {
                payload = tableSummaryPayload;
            }
        } else if (path.contains("/page/") && path.endsWith("/blocks")) {
            const int pageIdx = path.indexOf("/page/");
            const int pageNum = path.mid(pageIdx + 6).split('/').value(0).toInt();
            if (pageBlocksMap.contains(pageNum)) {
                payload = QJsonDocument(QJsonObject{
                    {QStringLiteral("blocks"), pageBlocksMap.value(pageNum)}
                }).toJson(QJsonDocument::Compact);
            } else {
                payload = R"({"error":"no blocks"})";
                status = "404 Not Found";
            }
        } else if (path.contains("/page/") && path.endsWith("/words")) {
            const int pageIdx = path.indexOf("/page/");
            const int pageNum = path.mid(pageIdx + 6).split('/').value(0).toInt();
            if (pageWordsMap.contains(pageNum)) {
                payload = QJsonDocument(pageWordsMap.value(pageNum)).toJson(QJsonDocument::Compact);
            } else {
                payload = R"({"error":"no words"})";
                status = "404 Not Found";
            }
        } else if (path.startsWith("/books/") && !path.contains("/page/")) {
            ++bookDetailRequests;
            const QString id = QString::fromUtf8(path.mid(int(qstrlen("/books/"))));
            if (id == QStringLiteral("demo") && !hideDemoBook) {
                payload = book;
            } else if (id == QStringLiteral("other") && includeOtherBook) {
                payload = otherBook;
            } else if (extraBooks.contains(id)) {
                payload = extraBooks.value(id);
            } else {
                payload = R"({"error":"Libro desconocido."})";
                status = "404 Not Found";
            }
        } else if (path.contains("/locate")) {
            const QByteArray query = path.split('?').value(1);
            const int position = query.split('=').value(1).toInt();
            locatedPositions.append(position);
            payload = locatePayloads.contains(position)
                ? locatePayloads.value(position)
                : QByteArrayLiteral(R"({"locatable":true,"x":10,"y":10,"width":100,"height":40,"imageWidth":1160,"imageHeight":1500})");
        } else if (path.contains("/page/")) {
            const int pageIdx = path.indexOf("/page/");
            const int pageNum = path.mid(pageIdx + 6).split('/').value(0).toInt();
            if (pageNum > 0)
                requestedPages.append(pageNum);
            // The synthetic fixtures have no rendered PDF page; return a valid
            // tiny image so QML's PDF view does not emit decoder warnings.
            QImage image(1, 1, QImage::Format_ARGB32);
            image.fill(Qt::white);
            QBuffer buffer(&payload);
            buffer.open(QIODevice::WriteOnly);
            image.save(&buffer, "PNG");
            type = "image/png";
        } else if (path == "/narration") {
            const auto request = QJsonDocument::fromJson(body).object();
            if (rejectNarration) {
                status = "500 Internal Server Error";
                payload = R"({"error":"Azure Speech unavailable"})";
            } else {
                auto &positions = request.value("mode").toString() == QStringLiteral("save")
                    ? storedNarration : prefetched;
                positions.append(request.value("position").toInt());
                payload = R"({"ok":true})";
            }
        } else if (path == "/speak") {
            ++speechRequests;
            lastOrigin = header(head, "origin");
            const QString spokenText = QJsonDocument::fromJson(body).object().value(QStringLiteral("text")).toString();
            spokenTexts.append(spokenText);
            payload = QByteArray("RIFF") + spokenText.toUtf8();
            type = "audio/wav";
        } else if (path == "/progress") {
            progressPosition = QJsonDocument::fromJson(body).object()
                                   .value(QStringLiteral("position")).toInt(-1);
            payload = R"({"ok":true})";
        } else if (path == "/api/devices") {
            payload = QJsonDocument(QJsonObject{
                {QStringLiteral("devices"), devicesList}
            }).toJson(QJsonDocument::Compact);
        } else if (path.startsWith("/api/sync/memory")) {
            payload = QJsonDocument(QJsonObject{
                {QStringLiteral("results"), memoryHits}
            }).toJson(QJsonDocument::Compact);
        } else if (path.startsWith("/api/sync/stats")) {
            if (method == "POST") {
                ++statsPosts;
                lastStatsPayload = QJsonDocument::fromJson(body).object();
                payload = R"({"device":"pc-qt6","books_upserted":1,"events_added":0})";
            } else {
                payload = statsGetPayload;
            }
        } else if (path.startsWith("/api/backup")) {
            ++backupGetRequests;
            lastBackupPath = path;
            payload = backupZipPayload;
            type = "application/zip";
        } else if (path == "/api/restore") {
            ++restorePostRequests;
            lastRestoreContentType = header(head, "content-type");
            lastRestoreBody = body;
            if (rejectRestore) {
                payload = R"({"error":"zip invalido"})";
                status = "400 Bad Request";
            } else {
                payload = R"({"ok":true,"schema_version":1,"restored_db":true,"restored_memory":2,"restored_notebooks":1,"restored_library":0,"skipped_library":0})";
            }
        } else if (path == "/import") {
            ++importPosts;
            lastImportName = header(head, "x-book-name");
            payload = R"({"id":"imported-book"})";
            addBook(syntheticBook(QStringLiteral("imported-book"), QStringLiteral("Importado")));
        } else if (path == "/models/api") {
            payload = R"(["gpt-4.1-mini","gpt-5-nano"])";
        } else if (path == "/models/chatgpt") {
            payload = R"(["gpt-6-luna"])";
        } else if (path == "/ask") {
            ++questionRequests;
            const auto question = QJsonDocument::fromJson(body).object();
            lastQuestion = question.value(QStringLiteral("question")).toString();
            lastQuestionModel = question.value(QStringLiteral("model")).toString();
            payload = askPayload;
        } else if (path == "/config") {
            if (method == "POST") {
                ++configPosts;
                lastPostedSpeed = QJsonDocument::fromJson(body).object()
                                      .value(QStringLiteral("playback_speed")).toDouble(0.0);
                payload = QJsonDocument(QJsonObject{
                    {QStringLiteral("ok"), true},
                    {QStringLiteral("playback_speed"), lastPostedSpeed}
                }).toJson(QJsonDocument::Compact);
            } else {
                ++configRequests;
                payload = QByteArray("{\"wake\":") + (wakeAvailable ? "true" : "false")
                    + ",\"playback_speed\":1.0,\"chatgpt\":{\"available\":true,\"connected\":false}}";
            }
        } else if (path == "/auth/start") {
            payload = R"({"url":"https://example.invalid/login"})";
        } else if (path == "/auth/logout") {
            payload = R"({"revoked":false})";
        } else if (path == "/transcribe") {
            payload = R"({"text":"texto sintético"})";
        } else if (path == "/transcribe/pcm") {
            ++pcmTranscriptions;
            payload = QJsonDocument(QJsonObject{
                {QStringLiteral("text"), pcmText}
            }).toJson(QJsonDocument::Compact);
        } else if (path == "/wake") {
            ++wakeRequests;
            lastWakeBody = body;
            payload = wakeAnswer;
        } else if (path == "/wake/stop") {
            ++wakeStops;
            payload = R"({"ok":true})";
        } else {
            payload = "{\"error\":\"Ruta desconocida.\"}";
        }
        if ((path == "/speak" && rejectSpeech) || (path == "/ask" && rejectQuestion))
            status = "503 Service Unavailable";
        const auto send = [socket, payload, type, status] {
            if (socket->state() != QAbstractSocket::ConnectedState)
                return;
            socket->write("HTTP/1.1 " + status + "\r\nContent-Type: " + type
                          + "\r\nContent-Length: " + QByteArray::number(payload.size())
                          + "\r\nConnection: close\r\n\r\n" + payload);
            socket->disconnectFromHost();
        };
        if (path == "/speak" && delayMs > 0)
            QTimer::singleShot(delayMs, socket, send);
        else if (path.contains("/locate") && locateDelaysMs.value(path.split('?').value(1).split('=').value(1).toInt(), 0) > 0)
            QTimer::singleShot(locateDelaysMs.value(path.split('?').value(1).split('=').value(1).toInt()), socket, send);
        else if (path == "/narration" && narrationDelayMs > 0)
            QTimer::singleShot(narrationDelayMs, socket, send);
        else if (path == "/books" && booksDelayMs > 0)
            QTimer::singleShot(booksDelayMs, socket, send);
        else if (path == "/wake" && wakeDelayMs > 0)
            QTimer::singleShot(wakeDelayMs, socket, send);
        else if (path == "/transcribe/pcm" && pcmDelayMs > 0)
            QTimer::singleShot(pcmDelayMs, socket, send);
        else if (path == "/api/restore" && restoreDelayMs > 0)
            QTimer::singleShot(restoreDelayMs, socket, send);
        else
            send();
    }

    QTcpServer m_server;
};

// The window's item with this objectName; a layout's or Loader's children are
// not QObject children of the window.
QQuickItem *item(QQuickItem *from, const QString &name) {
    for (QQuickItem *child : from->childItems()) {
        if (child->objectName() == name)
            return child;
        if (QQuickItem *found = item(child, name))
            return found;
    }
    return nullptr;
}

// Sets a variable for one test and puts the old value back, so the real
// library path can never leak into another test.
class EnvironmentVariable {
public:
    explicit EnvironmentVariable(const char *name) : m_name(name), m_had(qEnvironmentVariableIsSet(name)) {
        if (m_had)
            m_value = qgetenv(name);
    }
    ~EnvironmentVariable() {
        if (m_had)
            qputenv(m_name, m_value);
        else
            qunsetenv(m_name);
    }
    void set(const QByteArray &value) { qputenv(m_name, value); }

private:
    QByteArray m_name;
    bool m_had = false;
    QByteArray m_value;
};

QByteArray audioFile(const QUrl &source) {
    QFile file(source.toLocalFile());
    return file.open(QIODevice::ReadOnly) ? file.readAll() : QByteArray();
}

class FixedFilePicker : public FilePicker {
public:
    explicit FixedFilePicker(QString path) : m_path(std::move(path)) {}
    void pickFile(std::function<void(const QString &)> onResult) override { onResult(m_path); }
private:
    QString m_path;
};

// Feeds the controller synthetic 16 kHz PCM without touching a device.
class FakeVoiceInput : public VoiceInput {
public:
    bool available() const override { return availableValue; }
    bool start() override {
        ++starts;
        if (!availableValue)
            return false;
        m_running = true;
        return true;
    }
    void stop() override {
        if (m_running)
            ++stops;
        m_running = false;
    }
    bool running() const override { return m_running; }
    void feed(const QByteArray &pcm) {
        if (m_running)
            emit audioChunk(pcm);
    }
    void fail(const QString &message) {
        emit inputError(message);
    }

    bool availableValue = true;
    int starts = 0;
    int stops = 0;

private:
    bool m_running = false;
};

QByteArray pcmChunk(int amplitude = 0, int bytes = 6400) {
    QByteArray chunk(bytes, '\0');
    for (int i = 0; i + 1 < bytes; i += 2) {
        chunk[i] = char(amplitude & 0xff);
        chunk[i + 1] = char((amplitude >> 8) & 0xff);
    }
    return chunk;
}

} // namespace

class NativeTests : public QObject {
    Q_OBJECT
    QTemporaryDir settingsDirectory;

private slots:
    void init() {
        QSettings(QSettings::IniFormat, QSettings::UserScope, "Lumbre", "lector-native").clear();
    }

    void initTestCase() {
        QVERIFY(settingsDirectory.isValid());
        QSettings::setPath(QSettings::IniFormat, QSettings::UserScope, settingsDirectory.path());
        QQuickStyle::setStyle("Material");
        qInstallMessageHandler(messageHandler);
    }

    void themeReadsThePalette() {
        QTemporaryDir dir;
        QVERIFY(QDir(dir.path()).mkpath("theme"));
        QVERIFY(write(dir.path() + "/theme/colors.toml", "mode = \"light\"\n"
                                                         "accent = \"#112233\"\n"
                                                         "bg = #fafafa # paper\n"
                                                         "foreground = '#202020'\n"));

        Theme theme(dir.path());
        QCOMPARE(theme.accent(), QColor("#112233"));
        QCOMPARE(theme.background(), QColor("#fafafa"));
        QCOMPARE(theme.foreground(), QColor("#202020"));
        QVERIFY(theme.light());
    }

    void loadsTheSampleWhenTheServiceIsReady() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);

        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(controller.ready(), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QCOMPARE(controller.title(), QStringLiteral("Muestra sintética"));
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QCOMPARE(controller.text(), QStringLiteral("Primera frase de prueba."));
        QCOMPARE(controller.page(), 1);
        QCOMPARE(controller.pages(), 2);
    }

    void rejectsAnAddressThatIsNotLoopback() {
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), QStringLiteral("http://example.com:8765")), {},
                                    dir.path());
        controller.setReadinessTimeout(2000);

        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.error().isEmpty(), 3000);
        QCOMPARE(controller.mode(), QStringLiteral("error"));
        QVERIFY(!controller.ready());
        QVERIFY(controller.error().contains(QStringLiteral("dirección inválida")));
        // The owned process does not outlive the failure.
        QProcess *process = controller.findChild<QProcess *>();
        QVERIFY(process);
        QTRY_COMPARE(process->state(), QProcess::NotRunning);
    }

    void reportsAReadinessTimeout() {
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), QString()), {}, dir.path());
        controller.setReadinessTimeout(300);

        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(controller.error().contains(QStringLiteral("arranque")), 3000);
        QCOMPARE(controller.mode(), QStringLiteral("error"));
    }

    void narratesTheCurrentFragment() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        controller.toggle();
        QCOMPARE(controller.mode(), QStringLiteral("reading"));
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QVERIFY(controller.hasAudio());
        const QByteArray wav = audioFile(controller.audioSource());
        QVERIFY(wav.startsWith("RIFF"));
        QVERIFY(wav.contains("Primera frase de prueba."));
        QCOMPARE(service.speechRequests, 1);
        // The server only accepts a POST whose Origin is its own address.
        QCOMPARE(service.lastOrigin, service.url().toUtf8());
    }

    void highlightsTheCurrentFragmentWhenFollowing() {
        FakeService service;
        QVERIFY(service.listen());
        auto pdf = demoBook();
        pdf[QStringLiteral("kind")] = QStringLiteral("pdf");
        service.book = QJsonDocument(pdf).toJson(QJsonDocument::Compact);
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 1, 3000);
        QCOMPARE(controller.followReader(), false);
        // Abrir un libro PDF ya pide el resaltado del fragmento actual.
        QTRY_VERIFY_WITH_TIMEOUT(service.locatedPositions.contains(0), 3000);
        controller.toggleFollowReader();
        QTRY_VERIFY_WITH_TIMEOUT(controller.followReader(), 3000);
        // Cambiar de fragmento pide el resaltado del nuevo pasaje.
        controller.seek(1);
        QTRY_VERIFY_WITH_TIMEOUT(service.locatedPositions.contains(1), 3000);
        QCOMPARE(controller.followReader(), true);
        controller.toggleFollowReader();
        QCOMPARE(controller.followReader(), false);
    }

    void savesProgressAndNarratesWrittenQuestions() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 1, 3000);

        controller.seek(1);
        QTRY_COMPARE_WITH_TIMEOUT(service.progressPosition, 1, 3000);
        controller.ask(QStringLiteral("¿Qué explica este fragmento?"));
        QTRY_COMPARE_WITH_TIMEOUT(service.questionRequests, 1, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.answer(), QStringLiteral("Respuesta sintética."), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(controller.audioSource().toString().size() > 0, 3000);
        QVERIFY(audioFile(controller.audioSource()).contains("Respuesta sintética."));
        QCOMPARE(service.lastOrigin, service.url().toUtf8());
    }

    // The microphone path hands /transcribe's answer to handleTranscript;
    // these rows feed that same entry point with synthetic transcripts.
    void voiceCommandGrammarIsExplicit() {
        QVERIFY(!VoiceCommand::parseOpenCommand(QStringLiteral("¿Abrí el PDF de física?")).isCommand);
        QVERIFY(!VoiceCommand::parseOpenCommand(QStringLiteral("Hoy abrí el PDF de física.")).isCommand);
        QVERIFY(!VoiceCommand::parseOpenCommand(QStringLiteral("Me gustaría abrir el PDF.")).isCommand);
        QVERIFY(!VoiceCommand::parseOpenCommand(QStringLiteral("")).isCommand);

        const VoiceCommand::OpenRequest request =
            VoiceCommand::parseOpenCommand(QStringLiteral("¡Abrime el PDF de Física.pdf!"));
        QVERIFY(request.isCommand);
        QCOMPARE(request.query, QStringLiteral("fisica"));
        QCOMPARE(request.extension, QStringLiteral("pdf"));

        const QVariantList library{
            QVariantMap{{QStringLiteral("id"), QStringLiteral("1")},
                        {QStringLiteral("title"), QStringLiteral("Física I")},
                        {QStringLiteral("kind"), QStringLiteral("pdf")}},
            QVariantMap{{QStringLiteral("id"), QStringLiteral("2")},
                        {QStringLiteral("title"), QStringLiteral("Física II")},
                        {QStringLiteral("kind"), QStringLiteral("pdf")}},
        };
        const VoiceCommand::OpenRequest ambiguous =
            VoiceCommand::parseOpenCommand(QStringLiteral("abrí el pdf de física"));
        const VoiceCommand::Resolution shared = VoiceCommand::resolveOpen(ambiguous, library);
        QCOMPARE(shared.status, VoiceCommand::Resolution::Ambiguous);
        QCOMPARE(shared.candidates.size(), 2);

        const VoiceCommand::Resolution exact = VoiceCommand::resolveOpen(
            VoiceCommand::parseOpenCommand(QStringLiteral("abrí física ii")), library);
        QCOMPARE(exact.status, VoiceCommand::Resolution::Match);
        QCOMPARE(exact.id, QStringLiteral("2"));
    }

    void voiceOpensWithSpanishVariants_data() {
        QTest::addColumn<QString>("transcript");
        QTest::newRow("voseo-extension") << QStringLiteral("Abrí el PDF Física del Sonido.pdf");
        QTest::newRow("voseo-pronoun") << QStringLiteral("abrime la física del sonido");
        QTest::newRow("accents-punctuation") << QStringLiteral("¡ABRÍ «FÍSICA DEL SONIDO» EPUB!");
        QTest::newRow("politeness") << QStringLiteral("che, abrí el libro de física del sonido");
        QTest::newRow("post-verb-politeness") << QStringLiteral("Abrí, por favor, el PDF Física del Sonido");
        QTest::newRow("infinitive") << QStringLiteral("Abrir física del sonido");
        QTest::newRow("explicit-request") << QStringLiteral("quiero abrir el documento física del sonido");
    }

    void voiceOpensWithSpanishVariants() {
        QFETCH(QString, transcript);
        FakeService service;
        service.addBook(syntheticBook(QStringLiteral("fisica"), QStringLiteral("Física del Sonido")));
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 2, 3000);

        controller.handleTranscript(transcript);
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("fisica"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.title(), QStringLiteral("Física del Sonido"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.text(), QStringLiteral("Física del Sonido texto."), 3000);
        QVERIFY(controller.commandFeedback().contains(QStringLiteral("Abriendo")));
        QVERIFY(controller.commandFeedback().contains(QStringLiteral("Física del Sonido")));
        QCOMPARE(service.questionRequests, 0);
        QVERIFY(controller.transcript().isEmpty());
    }

    void voiceMatchesTitlesWithOrWithoutExtension() {
        FakeService service;
        service.addBook(syntheticBook(QStringLiteral("algebra"), QStringLiteral("Manual de Álgebra.pdf")));
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 2, 3000);

        // The catalog title carries the extension; the command does not.
        controller.handleTranscript(QStringLiteral("Abrí el PDF manual de álgebra"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("algebra"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.title(), QStringLiteral("Manual de Álgebra.pdf"), 3000);

        controller.openBook(QStringLiteral("demo"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("demo"), 3000);
        // Both sides carry it; neither part reaches the title query.
        controller.handleTranscript(QStringLiteral("abrí manual de algebra.pdf"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("algebra"), 3000);
    }

    void voiceReportsAmbiguityAndMissingBooks() {
        FakeService service;
        service.addBook(syntheticBook(QStringLiteral("f1"), QStringLiteral("Física I")));
        service.addBook(syntheticBook(QStringLiteral("f2"), QStringLiteral("Física II")));
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 3, 3000);

        controller.handleTranscript(QStringLiteral("Abrí el PDF de física"));
        QTRY_VERIFY_WITH_TIMEOUT(controller.commandFeedback().contains(QStringLiteral("varios")), 3000);
        QVERIFY(controller.commandFeedback().contains(QStringLiteral("Física I")));
        QVERIFY(controller.commandFeedback().contains(QStringLiteral("Física II")));
        QCOMPARE(controller.bookId(), QStringLiteral("demo"));
        QCOMPARE(controller.title(), QStringLiteral("Muestra sintética"));
        QCOMPARE(service.questionRequests, 0);

        // An exact title wins over the shared prefix.
        controller.handleTranscript(QStringLiteral("abrí el pdf física ii"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("f2"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.title(), QStringLiteral("Física II"), 3000);
        QVERIFY(controller.commandFeedback().contains(QStringLiteral("Abriendo")));

        controller.handleTranscript(QStringLiteral("abrí el pdf de química"));
        QTRY_VERIFY_WITH_TIMEOUT(controller.commandFeedback().contains(QStringLiteral("No encontré")), 3000);
        QCOMPARE(controller.bookId(), QStringLiteral("f2"));
        QCOMPARE(service.questionRequests, 0);
    }

    void voiceLeavesQuestionsAndDictationAlone() {
        FakeService service;
        service.addBook(syntheticBook(QStringLiteral("fisica"), QStringLiteral("Física")));
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 2, 3000);

        const QStringList ordinary{
            QStringLiteral("¿Podés abrir el PDF de física?"),
            QStringLiteral("¿Qué dice la página?"),
            QStringLiteral("Hoy abrí el PDF de física y leí dos capítulos."),
            QStringLiteral("Me gustaría entender la física del sonido."),
        };
        for (const QString &text : ordinary) {
            controller.handleTranscript(text);
            QCOMPARE(controller.transcript(), text);
            QVERIFY(controller.commandFeedback().isEmpty());
            QCOMPARE(controller.bookId(), QStringLiteral("demo"));
        }
        QCOMPARE(service.questionRequests, 0);

        // The existing written-question path is untouched by the command.
        controller.ask(controller.transcript());
        QTRY_COMPARE_WITH_TIMEOUT(service.questionRequests, 1, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.answer(), QStringLiteral("Respuesta sintética."), 3000);
    }

    void refreshesTheCatalogPeriodicallyWithoutDuplicatingRequests() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 1, 3000);

        controller.setLibraryRefreshInterval(80);
        service.addBook(syntheticBook(QStringLiteral("nuevo"), QStringLiteral("Nuevo Libro")));
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 2, 3000);
        // The periodic read preserves the open book and its controls.
        QCOMPARE(controller.bookId(), QStringLiteral("demo"));
        QCOMPARE(controller.title(), QStringLiteral("Muestra sintética"));
        QCOMPARE(controller.position(), 0);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));

        // One request at a time: overlapping refreshes share the in-flight GET.
        controller.setLibraryRefreshInterval(60000);
        QTest::qWait(500);
        service.booksDelayMs = 300;
        const int before = service.booksRequests;
        for (int i = 0; i < 5; ++i)
            controller.refreshLibrary();
        QTest::qWait(50);
        QCOMPARE(service.booksRequests, before + 1);
        QTest::qWait(400);
        QCOMPARE(service.booksRequests, before + 1);
        QCOMPARE(controller.library().size(), 2);
        QCOMPARE(controller.bookId(), QStringLiteral("demo"));
    }

    void windowShowsVoiceCommandFeedbackWithoutOverwritingTheQuestion() {
        qmlWarnings.clear();
        FakeService service;
        service.addBook(syntheticBook(QStringLiteral("calculo"), QStringLiteral("Cálculo I")));
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        Theme theme(dir.path());

        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 2, 3000);
        auto *question = item(window->contentItem(), QStringLiteral("question"));
        auto *feedback = item(window->contentItem(), QStringLiteral("commandFeedback"));
        auto *library = item(window->contentItem(), QStringLiteral("library"));
        QVERIFY(question && feedback && library);
        QVERIFY(!feedback->isVisible());
        QVERIFY(question->setProperty("text", QStringLiteral("¿Qué dice el capítulo?")));

        controller.handleTranscript(QStringLiteral("Abrí el PDF Cálculo I.pdf"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("calculo"), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(feedback->isVisible(), 3000);
        QVERIFY(feedback->property("text").toString().contains(QStringLiteral("Abriendo")));
        // Neither the question nor the selection is overwritten by a command.
        QCOMPARE(question->property("text").toString(), QStringLiteral("¿Qué dice el capítulo?"));
        QVERIFY(library->isVisible());

        // Ordinary dictation keeps the existing behavior.
        controller.handleTranscript(QStringLiteral("Hoy abrí el PDF y leí dos capítulos."));
        QTRY_COMPARE_WITH_TIMEOUT(question->property("text").toString(),
                                  QStringLiteral("Hoy abrí el PDF y leí dos capítulos."), 3000);
        QTRY_VERIFY(!feedback->isVisible());
        QCOMPARE(controller.bookId(), QStringLiteral("calculo"));

        // A catalog refresh keeps the open book selected.
        service.addBook(syntheticBook(QStringLiteral("otro"), QStringLiteral("Otro Libro")));
        controller.refreshLibrary();
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 3, 3000);
        QCOMPARE(controller.bookId(), QStringLiteral("calculo"));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
    }

    void providerSelectionAndUntrustedAuthUrlAreSafe() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(controller.ready(), 3000);
        controller.setProvider(QStringLiteral("api"));
        QCOMPARE(controller.provider(), QStringLiteral("api"));
        controller.setProvider(QStringLiteral("invalid"));
        QCOMPARE(controller.provider(), QStringLiteral("api"));
        controller.connectChatGPT();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.error().isEmpty(), 3000);
        QVERIFY(controller.error().contains(QStringLiteral("inválida")));
        controller.stop();
    }

    void restoresTheSelectedModelAndUsesItForQuestions() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        const auto command = startScript(dir.path(), service.url());
        {
            Controller controller;
            controller.setServerCommand(command, {}, dir.path());
            controller.start();
            QTRY_VERIFY(controller.ready());
            controller.setProvider("api");
            QTRY_VERIFY(controller.models().contains("gpt-5-nano"));
            controller.setSelectedModel("gpt-5-nano");
            controller.setProvider("chatgpt");
            QTRY_VERIFY(controller.models().contains("gpt-6-luna"));
            controller.setSelectedModel("gpt-6-luna");
            controller.setVoiceMode("cloud");
            controller.stop();
        }

        Controller controller;
        QCOMPARE(controller.provider(), QStringLiteral("chatgpt"));
        QCOMPARE(controller.selectedModel(), QStringLiteral("gpt-6-luna"));
        QCOMPARE(controller.voiceMode(), QStringLiteral("cloud"));
        controller.setServerCommand(command, {}, dir.path());
        controller.start();
        QTRY_VERIFY(controller.models().contains("gpt-6-luna"));
        QTRY_VERIFY(controller.size() > 0);
        controller.ask("Pregunta de prueba");
        QTRY_COMPARE(service.lastQuestionModel, QStringLiteral("gpt-6-luna"));

        controller.setProvider("api");
        QCOMPARE(controller.selectedModel(), QStringLiteral("gpt-5-nano"));
        controller.setSelectedModel({});
        Controller reopened;
        QCOMPARE(reopened.provider(), QStringLiteral("api"));
        QVERIFY(reopened.selectedModel().isEmpty());
        controller.stop();
    }

    void discardsNarrationFromAPausedRevision() {
        FakeService service;
        QVERIFY(service.listen());
        service.delayMs = 400;
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        controller.toggle();
        controller.toggle();
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QTest::qWait(700);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QVERIFY(controller.audioSource().isEmpty());
        QVERIFY(!controller.hasAudio());
    }

    void discardsNarrationFromAStaleSeek() {
        FakeService service;
        QVERIFY(service.listen());
        service.delayMs = 300;
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        controller.toggle();
        controller.seek(1);
        QCOMPARE(controller.position(), 1);
        QCOMPARE(controller.mode(), QStringLiteral("reading"));
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        const QByteArray wav = audioFile(controller.audioSource());
        QVERIFY(wav.contains("Segunda frase de prueba."));
        QVERIFY(!wav.contains("Primera frase de prueba."));
    }

    void prefetchesAndSavesNarrationWithoutBlockingPlayback() {
        FakeService service;
        QVERIFY(service.listen());
        auto epub = demoBook();
        epub[QStringLiteral("kind")] = QStringLiteral("epub");
        epub[QStringLiteral("position")] = 1;
        auto parts = epub.value(QStringLiteral("parts")).toArray();
        while (parts.size() < 6)
            parts.append(parts.last());
        epub[QStringLiteral("parts")] = parts;
        service.book = QJsonDocument(epub).toJson(QJsonDocument::Compact);
        service.narrationDelayMs = 300;
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE(service.prefetched.size(), 1);
        QCOMPARE(service.prefetched.first(), 1);

        controller.play();
        QTRY_VERIFY(!controller.audioSource().isEmpty());
        QCOMPARE(service.speechRequests, 1);
        controller.pause();
        QTRY_COMPARE(service.prefetched, (QList<int>{1, 2, 3, 4, 5}));

        controller.toggleSaveNarration();
        QTRY_COMPARE(service.storedNarration, (QList<int>{0}));
        controller.toggleSaveNarration();
        QTest::qWait(350);
        QVERIFY(!controller.savingNarration());
        QCOMPARE(service.storedNarration, (QList<int>{0}));
        controller.toggleSaveNarration();
        QTRY_VERIFY(controller.narrationSaved());
        QCOMPARE(service.storedNarration, (QList<int>{0, 0, 1, 2, 3, 4, 5}));
    }

    void canRetryNarrationAfterAFailedBackwardSeek() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        controller.seek(1);
        controller.play();
        QTRY_VERIFY(!controller.audioSource().isEmpty());

        service.rejectSpeech = true;
        controller.previousPart();
        QTRY_VERIFY(!controller.error().isEmpty());
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QVERIFY(controller.ready());
        QCOMPARE(controller.position(), 0);
        QVERIFY(controller.audioSource().isEmpty());

        service.rejectSpeech = false;
        controller.play();
        QTRY_VERIFY(!controller.audioSource().isEmpty());
        QVERIFY(audioFile(controller.audioSource()).contains("Primera frase de prueba."));
        QVERIFY(controller.error().isEmpty());
    }

    void advancesWhenTheAudioFinishes() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        controller.toggle();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        const QUrl first = controller.audioSource();

        controller.audioFinished();
        QCOMPARE(controller.position(), 1);
        QCOMPARE(controller.mode(), QStringLiteral("reading"));
        QTRY_VERIFY_WITH_TIMEOUT(controller.audioSource() != first && !controller.audioSource().isEmpty(), 3000);
        QVERIFY(audioFile(controller.audioSource()).contains("Segunda frase de prueba."));

        controller.audioFinished();
        QCOMPARE(controller.position(), 2);
        controller.audioFinished();
        QCOMPARE(controller.mode(), QStringLiteral("finished"));
        QVERIFY(controller.audioSource().isEmpty());
    }

    void keepsTheServiceAliveAcrossAPause() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QProcess *process = controller.findChild<QProcess *>();
        QVERIFY(process);

        controller.toggle();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        controller.pause();
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QVERIFY(controller.ready());
        QCOMPARE(process->state(), QProcess::Running);
    }

    void voiceConversationRequiresTheLocalModelAndMicrophone() {
        {
            FakeService service;
            service.wakeAvailable = false;
            QVERIFY(service.listen());
            QTemporaryDir dir;
            Controller controller;
            FakeVoiceInput input;
            controller.setVoiceInput(&input);
            controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
            controller.start();
            QTRY_VERIFY_WITH_TIMEOUT(controller.ready(), 3000);
            QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

            controller.setConversationEnabled(true);
            QVERIFY(!controller.conversationEnabled());
            QVERIFY(controller.conversationStatus().contains(QStringLiteral("modelo")));
            QVERIFY(controller.error().contains(QStringLiteral("modelo")));
            QCOMPARE(input.starts, 0);
            controller.stop();
        }
        {
            FakeService service;
            QVERIFY(service.listen());
            QTemporaryDir dir;
            Controller controller;
            FakeVoiceInput input;
            input.availableValue = false;
            controller.setVoiceInput(&input);
            controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
            controller.start();
            QTRY_VERIFY_WITH_TIMEOUT(controller.ready(), 3000);
            QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

            controller.setConversationEnabled(true);
            QVERIFY(!controller.conversationEnabled());
            QVERIFY(controller.conversationStatus().contains(QStringLiteral("micrófono")));
            QVERIFY(controller.error().contains(QStringLiteral("micrófono")));
            QCOMPARE(input.starts, 0);
            controller.stop();
        }
    }

    void voiceConversationInterruptsAndResumesFromTheSameFragment() {
        FakeService service;
        service.wakeAnswer = R"({"wake":true,"text":"espera"})";
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        FakeVoiceInput input;
        controller.setVoiceInput(&input);
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

        controller.setConversationEnabled(true);
        QVERIFY(controller.conversationEnabled());
        QCOMPARE(controller.conversationState(), QStringLiteral("waiting"));
        controller.play();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("listening"), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(input.running(), 3000);

        input.feed(pcmChunk(0));
        QTRY_COMPARE_WITH_TIMEOUT(service.wakeRequests, 1, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.mode(), QStringLiteral("paused"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("question"), 3000);
        QCOMPARE(controller.position(), 0);
        QVERIFY(input.running());

        input.feed(pcmChunk(2000));
        for (int i = 0; i < 5; ++i)
            input.feed(pcmChunk(0));
        QTRY_COMPARE_WITH_TIMEOUT(service.pcmTranscriptions, 1, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.questionRequests, 1, 3000);
        QCOMPARE(service.lastQuestion, QStringLiteral("¿Qué es esto?"));
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QVERIFY(audioFile(controller.audioSource()).contains("Respuesta sintética."));
        QCOMPARE(controller.conversationState(), QStringLiteral("answering"));
        QVERIFY(!input.running());
        QVERIFY(service.wakeStops > 0);

        // The answer cannot reach the recognizer: capture is closed while it
        // plays, so its own voice cannot interrupt the book a second time.
        const int wakeRequests = service.wakeRequests;
        input.feed(pcmChunk(0));
        QCOMPARE(service.wakeRequests, wakeRequests);

        controller.audioFinished();
        QTRY_COMPARE_WITH_TIMEOUT(controller.mode(), QStringLiteral("reading"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("listening"), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(input.running(), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QVERIFY(audioFile(controller.audioSource()).contains("Primera frase de prueba."));
        QCOMPARE(controller.position(), 0);
        QVERIFY(input.starts >= 2);
        controller.stop();
    }

    void manualPauseDoesNotResumeAnOldVoiceConversation() {
        FakeService service;
        service.wakeAnswer = R"({"wake":true})";
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        FakeVoiceInput input;
        controller.setVoiceInput(&input);
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

        controller.setConversationEnabled(true);
        controller.play();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("listening"), 3000);
        input.feed(pcmChunk(0));
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("question"), 3000);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));

        controller.pause();
        QCOMPARE(controller.conversationState(), QStringLiteral("waiting"));
        QVERIFY(!input.running());
        const int transcriptions = service.pcmTranscriptions;
        input.feed(pcmChunk(2000));
        for (int i = 0; i < 5; ++i)
            input.feed(pcmChunk(0));
        QTest::qWait(200);
        QCOMPARE(service.pcmTranscriptions, transcriptions);
        QCOMPARE(service.questionRequests, 0);

        controller.audioFinished();
        QTest::qWait(200);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QVERIFY(controller.audioSource().isEmpty());
        controller.stop();
    }

    void voiceErrorDoesNotResumeAnOldReading() {
        FakeService service;
        service.wakeAnswer = R"({"wake":true})";
        service.rejectQuestion = true;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        FakeVoiceInput input;
        controller.setVoiceInput(&input);
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

        controller.setConversationEnabled(true);
        controller.play();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("listening"), 3000);
        input.feed(pcmChunk(0));
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("question"), 3000);
        input.feed(pcmChunk(2000));
        for (int i = 0; i < 5; ++i)
            input.feed(pcmChunk(0));
        QTRY_COMPARE_WITH_TIMEOUT(service.questionRequests, 1, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(!controller.error().isEmpty(), 3000);
        QCOMPARE(controller.conversationState(), QStringLiteral("waiting"));
        QCOMPARE(controller.mode(), QStringLiteral("paused"));

        const int speechRequests = service.speechRequests;
        controller.audioFinished();
        QTest::qWait(200);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QCOMPARE(service.speechRequests, speechRequests);
        QVERIFY(controller.audioSource().isEmpty());
        controller.stop();
    }

    void microphoneDisconnectDoesNotResumeAnInterruptedReading() {
        FakeService service;
        service.wakeAnswer = R"({"wake":true})";
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        FakeVoiceInput input;
        controller.setVoiceInput(&input);
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

        controller.setConversationEnabled(true);
        controller.play();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("listening"), 3000);
        input.feed(pcmChunk(0));
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("question"), 3000);

        input.fail(QStringLiteral("Micrófono desconectado."));
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QCOMPARE(controller.conversationState(), QStringLiteral("off"));
        QVERIFY(!input.running());
        QVERIFY(controller.audioSource().isEmpty());
        QVERIFY(controller.error().contains(QStringLiteral("desconectado")));
        controller.audioFinished();
        QTest::qWait(200);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QCOMPARE(service.pcmTranscriptions, 0);
        QCOMPARE(service.questionRequests, 0);
        controller.stop();
    }

    void changingTheBookCancelsThePendingVoiceReturn() {
        FakeService service;
        service.wakeAnswer = R"({"wake":true})";
        service.includeOtherBook = true;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        FakeVoiceInput input;
        controller.setVoiceInput(&input);
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

        controller.setConversationEnabled(true);
        controller.play();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("listening"), 3000);
        input.feed(pcmChunk(0));
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("question"), 3000);
        const int speechRequests = service.speechRequests;

        controller.openBook(QStringLiteral("other"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.title(), QStringLiteral("Otro libro"), 3000);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QCOMPARE(controller.conversationState(), QStringLiteral("waiting"));
        controller.audioFinished();
        QTest::qWait(200);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QCOMPARE(service.speechRequests, speechRequests);
        controller.stop();
    }

    void staleWakeReplyIsDiscardedAfterAPause() {
        FakeService service;
        service.wakeAnswer = R"({"wake":true})";
        service.wakeDelayMs = 250;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        FakeVoiceInput input;
        controller.setVoiceInput(&input);
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

        controller.setConversationEnabled(true);
        controller.play();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.conversationState(), QStringLiteral("listening"), 3000);
        input.feed(pcmChunk(0));
        QTRY_COMPARE_WITH_TIMEOUT(service.wakeRequests, 1, 3000);
        controller.pause();
        QTest::qWait(400);
        QCOMPARE(controller.conversationState(), QStringLiteral("waiting"));
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QCOMPARE(service.pcmTranscriptions, 0);
        QCOMPARE(service.questionRequests, 0);
        QVERIFY(!input.running());
        controller.stop();
    }

    void disablingTheConversationReleasesTheMicrophone() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        FakeVoiceInput input;
        controller.setVoiceInput(&input);
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.configRequests, 1, 3000);

        controller.setConversationEnabled(true);
        controller.play();
        QTRY_VERIFY_WITH_TIMEOUT(input.running(), 3000);
        QVERIFY(input.starts > 0);
        controller.setConversationEnabled(false);
        QVERIFY(!controller.conversationEnabled());
        QVERIFY(!input.running());
        QVERIFY(input.stops > 0);
        QCOMPARE(controller.conversationState(), QStringLiteral("off"));
        QVERIFY(controller.conversationStatus().isEmpty());
        controller.stop();
    }

    void stopsTheOwnedService() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(controller.ready(), 3000);
        QProcess *process = controller.findChild<QProcess *>();
        QVERIFY(process);

        controller.stop();
        QVERIFY(!controller.ready());
        QCOMPARE(process->state(), QProcess::NotRunning);
    }

    void reportsAServiceThatExits() {
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), QStringLiteral("http://127.0.0.1:1"), true), {},
                                    dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.error().isEmpty(), 3000);
        QCOMPARE(controller.mode(), QStringLiteral("error"));
    }

    // The real service, with a temporary library: it must still answer the
    // sample and synthesize a WAV through /speak.
    void opensTheRealSampleThroughPython() {
        const QString app = QStringLiteral(LECTOR_ROOT "/app.py");
        QVERIFY2(QFileInfo::exists(app), qPrintable(app));
        QTemporaryDir data;
        QVERIFY(data.isValid());
        EnvironmentVariable environment("LECTOR_DATA");
        environment.set(data.path().toUtf8());

        Controller controller;
        controller.setReadinessTimeout(8000);
        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(controller.ready(), 10000);
        QTRY_VERIFY_WITH_TIMEOUT(controller.size() > 0, 10000);
        QVERIFY(controller.title().contains(QStringLiteral("Una pregunta")));

        const bool hasLocalTts =
            !QStandardPaths::findExecutable(QStringLiteral("espeak-ng")).isEmpty() ||
            !QStandardPaths::findExecutable(QStringLiteral("espeak")).isEmpty() ||
            !QStandardPaths::findExecutable(QStringLiteral("piper")).isEmpty();
        if (!hasLocalTts) {
            controller.stop();
            QSKIP("TTS local (espeak-ng/espeak/piper) no instalado");
        }

        controller.play();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 20000);
        QCOMPARE(audioFile(controller.audioSource()).left(4), QByteArray("RIFF"));
        controller.stop();
    }

    void importsBooksThroughInjectedPickerAndPersistsProgress() {
        const QString fixtures = QStringLiteral(LECTOR_ROOT "/tests/fixtures.py");
        QVERIFY(QFileInfo::exists(fixtures));
        QTemporaryDir generated;
        QVERIFY(generated.isValid());
        for (const QString &format : {QStringLiteral("epub"), QStringLiteral("pdf")}) {
            const QString path = generated.path() + "/Prueba ñ (100%)." + format;
            QProcess python;
            python.start(QStringLiteral("python3"),
                         {QStringLiteral("-c"),
                          QStringLiteral("import sys; sys.path.insert(0, sys.argv[1]); "
                                         "import fixtures; sys.stdout.buffer.write(fixtures.%1())")
                              .arg(format),
                          QFileInfo(fixtures).absolutePath()});
            QVERIFY(python.waitForStarted());
            QVERIFY(python.waitForFinished(10000));
            QCOMPARE(python.exitCode(), 0);
            QVERIFY(write(path, python.readAllStandardOutput()));

            QTemporaryDir data;
            QVERIFY(data.isValid());
            {
                EnvironmentVariable environment("LECTOR_DATA");
                environment.set(data.path().toUtf8());
                Controller controller;
                FixedFilePicker picker(path);
                controller.setFilePicker(&picker);
                controller.setReadinessTimeout(8000);
                controller.start();
                QTRY_VERIFY_WITH_TIMEOUT(controller.ready(), 10000);
                controller.importBook();
                QTRY_VERIFY_WITH_TIMEOUT(!controller.bookId().isEmpty()
                                             && controller.bookId() != QStringLiteral("demo"),
                                         15000);
                const QString id = controller.bookId();
                QTRY_COMPARE_WITH_TIMEOUT(controller.format(), format, 10000);
                QTRY_VERIFY_WITH_TIMEOUT(controller.size() > 1, 10000);
                QVERIFY(controller.text().contains(format == QStringLiteral("epub")
                                                       ? QStringLiteral("Primer capítulo.")
                                                       : QStringLiteral("La primera frase.")));
                const auto catalogContainsBook = [&controller, &id]() {
                    const QVariantList library = controller.library();
                    return std::any_of(library.cbegin(), library.cend(),
                                       [&id](const QVariant &entry) {
                                           return entry.toMap().value(QStringLiteral("id")).toString() == id;
                    });
                };
                QTRY_VERIFY_WITH_TIMEOUT(catalogContainsBook(), 10000);
                controller.seek(1);
                QCOMPARE(controller.position(), 1);
                const auto persisted = [&data, &id]() {
                    QProcess query;
                    query.start(QStringLiteral("python3"),
                                {QStringLiteral("-c"),
                                 QStringLiteral("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                                                "r=c.execute('select position from books where id=?', "
                                                "(sys.argv[2],)).fetchone(); sys.exit(0 if r and r[0]==1 else 1)"),
                                 data.path() + QStringLiteral("/library.sqlite3"), id});
                    return query.waitForStarted() && query.waitForFinished(3000) && query.exitCode() == 0;
                };
                QTRY_VERIFY_WITH_TIMEOUT(persisted(), 10000);
                controller.stop();

                Controller reopened;
                reopened.setReadinessTimeout(8000);
                reopened.start();
                QTRY_VERIFY_WITH_TIMEOUT(reopened.ready(), 10000);
                reopened.openBook(id);
                QTRY_COMPARE_WITH_TIMEOUT(reopened.bookId(), id, 10000);
                QTRY_COMPARE_WITH_TIMEOUT(reopened.position(), 1, 10000);
                QCOMPARE(reopened.format(), format);
                QVERIFY(reopened.text().contains(format == QStringLiteral("epub")
                                                     ? QStringLiteral("Otra frase.")
                                                     : QStringLiteral("La segunda frase.")));
                reopened.stop();
            }
        }
    }

    void windowShowsTheSampleAndMovesThroughIt() {
        qmlWarnings.clear();
        FakeService service;
        auto pdf = demoBook();
        pdf[QStringLiteral("kind")] = QStringLiteral("pdf");
        service.book = QJsonDocument(pdf).toJson(QJsonDocument::Compact);
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        FakeVoiceInput input;
        controller.setVoiceInput(&input);
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        Theme theme(dir.path());

        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QQuickItem *fragment = item(window->contentItem(), QStringLiteral("fragment"));
        QVERIFY(fragment);
        QTRY_VERIFY(fragment->property("text").toString().contains(QStringLiteral("Primera frase de prueba.")));
        QVERIFY(fragment->property("text").toString().contains(QStringLiteral("Segunda frase de prueba.")));
        QCOMPARE(controller.text(), QStringLiteral("Primera frase de prueba."));
        QCOMPARE(window->title(), QStringLiteral("Muestra sintética"));

        auto *reader = item(window->contentItem(), "readerView");
        auto *pageImage = item(window->contentItem(), "pageImage");
        auto *toolbar = item(window->contentItem(), "toolbar");
        auto *questionPanel = item(window->contentItem(), "questionPanel");
        auto *question = item(window->contentItem(), "question");
        auto *conversation = item(window->contentItem(), "conversation");
        auto *conversationIndicator = item(window->contentItem(), "conversationIndicator");
        QVERIFY(reader && pageImage && toolbar && questionPanel && question);
        QVERIFY(conversation && conversationIndicator);
        QVERIFY(!conversationIndicator->isVisible());
        QTRY_VERIFY(pageImage->isVisible());
        window->resize(560, 540);
        QTRY_COMPARE(window->contentItem()->width(), qreal(560));
        const qreal initialPageWidth = pageImage->width();
        QVERIFY(initialPageWidth > 0);
        const qreal initialPageHeight = pageImage->height();
        QTest::keyClick(window, Qt::Key_Plus);
        QTRY_COMPARE(reader->property("zoomLevel").toInt(), 1);
        QTRY_VERIFY(pageImage->width() > initialPageWidth && pageImage->height() > initialPageHeight);
        QVERIFY(reader->property("contentWidth").toReal() > reader->width());
        QVERIFY(reader->property("contentHeight").toReal() > reader->height());
        const qreal rightEdge = reader->property("contentWidth").toReal() - reader->width();
        QVERIFY(reader->setProperty("contentX", rightEdge));
        QCOMPARE(reader->property("contentX").toReal(), rightEdge);
        QTest::keyClick(window, Qt::Key_H);
        QTRY_VERIFY(reader->property("contentX").toReal() < rightEdge);
        QTest::keyClick(window, Qt::Key_L);
        QTRY_COMPARE(reader->property("contentX").toReal(), rightEdge);
        QTest::keyClick(window, Qt::Key_L);
        QCOMPARE(reader->property("contentX").toReal(), rightEdge);
        QTest::keyClick(window, Qt::Key_J);
        QTRY_VERIFY(reader->property("contentY").toReal() > 0);
        QTest::keyClick(window, Qt::Key_K);
        QTRY_COMPARE(reader->property("contentY").toReal(), qreal(0));
        QTest::keyClick(window, Qt::Key_Minus);
        QTRY_COMPARE(reader->property("zoomLevel").toInt(), 0);

        QTest::keyClick(window, Qt::Key_Z);
        QTRY_VERIFY(!toolbar->isVisible() && !questionPanel->isVisible());
        QVERIFY(pageImage->isVisible());
        QTest::keyClick(window, Qt::Key_Plus);
        QTRY_COMPARE(reader->property("zoomLevel").toInt(), 1);
        const qreal focusX = reader->property("contentX").toReal();
        QTest::keyClick(window, Qt::Key_H);
        QTRY_VERIFY(reader->property("contentX").toReal() < focusX);
        QTest::keyClick(window, Qt::Key_L);
        QTRY_COMPARE(reader->property("contentX").toReal(), focusX);
        QTest::keyClick(window, Qt::Key_J);
        QTRY_VERIFY(reader->property("contentY").toReal() > 0);
        QTest::keyClick(window, Qt::Key_K);
        QTRY_COMPARE(reader->property("contentY").toReal(), qreal(0));
        QCOMPARE(controller.position(), 0);
        QTest::keyClick(window, Qt::Key_0);
        QTRY_COMPARE(reader->property("zoomLevel").toInt(), 0);
        QTest::keyClick(window, Qt::Key_Escape);
        QTRY_VERIFY(toolbar->isVisible() && questionPanel->isVisible());

        auto *zoomIn = item(window->contentItem(), "zoomIn");
        QVERIFY(zoomIn);
        QVERIFY(QMetaObject::invokeMethod(zoomIn, "click"));
        QTRY_COMPARE(reader->property("zoomLevel").toInt(), 1);
        QTest::keyClick(window, Qt::Key_0);
        QTRY_COMPARE(reader->property("zoomLevel").toInt(), 0);

        controller.toggleTextView();
        QTRY_VERIFY(fragment->isVisible());
        QTest::keyClick(window, Qt::Key_Z);
        QTRY_VERIFY(!toolbar->isVisible() && fragment->isVisible());
        const int initialFontSize = fragment->property("font").value<QFont>().pixelSize();
        QTest::keyClick(window, Qt::Key_Plus);
        QTRY_VERIFY(fragment->property("font").value<QFont>().pixelSize() > initialFontSize);
        QTest::keyClick(window, Qt::Key_0);
        QTRY_COMPARE(fragment->property("font").value<QFont>().pixelSize(), initialFontSize);
        QTest::keyClick(window, Qt::Key_Z);
        QTRY_VERIFY(toolbar->isVisible());

        for (int width : {560, 920}) {
            window->resize(width, 540);
            QTRY_COMPARE(window->contentItem()->width(), qreal(width));
            for (const QStringList &row : {
                     QStringList{"library", "import", "zoomOut", "zoomIn", "textMode",
                                 "previous", "next", "play", "studyToggle"},
                     QStringList{"question", "conversation", "record", "send", "settings", "saveNarration"}}) {
                qreal previousRight = 0;
                for (const QString &name : row) {
                    auto *control = item(window->contentItem(), name);
                    QVERIFY2(control && control->isVisible(), qPrintable(name));
                    const auto bounds = control->mapRectToItem(window->contentItem(), control->boundingRect());
                    QVERIFY2(bounds.left() >= previousRight && bounds.right() <= width, qPrintable(name));
                    QVERIFY2(bounds.top() >= 0 && bounds.bottom() <= window->height(), qPrintable(name));
                    previousRight = bounds.right();
                }
            }
        }

        auto *settingsButton = item(window->contentItem(), "settings");
        auto *settingsDialog = window->findChild<QObject *>("settingsDialog");
        QVERIFY(settingsButton && settingsDialog);
        QVERIFY(!settingsDialog->property("opened").toBool());
        QVERIFY(QMetaObject::invokeMethod(settingsButton, "click"));
        QTRY_VERIFY(settingsDialog->property("opened").toBool());
        auto *settingsContent = settingsDialog->property("contentItem").value<QQuickItem *>();
        QVERIFY(settingsContent);
        QVERIFY(item(settingsContent, "provider")->isVisible());
        controller.setProvider("api");
        QTRY_VERIFY(item(settingsContent, "modelSelector")->isVisible());
        QTest::keyClick(window, Qt::Key_Escape);
        QTRY_VERIFY(!settingsDialog->property("visible").toBool());

        QAccessibleInterface *conversationAccessible = QAccessible::queryAccessibleInterface(conversation);
        QVERIFY(conversationAccessible);
        QVERIFY(conversationAccessible->text(QAccessible::Name).contains(QStringLiteral("conversación")));

        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier,
                          conversation->mapToScene(conversation->boundingRect().center()).toPoint());
        QTRY_VERIFY(controller.conversationEnabled());
        QTRY_VERIFY(conversationIndicator->isVisible());
        QVERIFY(controller.conversationStatus().contains(QStringLiteral("Conversación activada")));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier,
                          conversation->mapToScene(conversation->boundingRect().center()).toPoint());
        QTRY_VERIFY(!controller.conversationEnabled());
        QTRY_VERIFY(!conversationIndicator->isVisible());

        // Bare Right / Left now turn pages; Shift+Right / Shift+Left step fragments.
        QTest::keyClick(window, Qt::Key_Right);
        QTRY_COMPARE(controller.page(), 2);
        QCOMPARE(controller.position(), 2);
        QCOMPARE(controller.text(), QStringLiteral("Tercera frase de prueba."));
        QTest::keyClick(window, Qt::Key_Left);
        QTRY_COMPARE(controller.page(), 1);
        QCOMPARE(controller.position(), 0);
        QTest::keyClick(window, Qt::Key_Right, Qt::ShiftModifier);
        QTRY_COMPARE(controller.position(), 1);
        QCOMPARE(controller.text(), QStringLiteral("Segunda frase de prueba."));
        QVERIFY(fragment->property("text").toString().contains(QStringLiteral("Segunda frase de prueba.")));
        controller.toggleTextView();
        QTRY_VERIFY(pageImage->isVisible());
        question->forceActiveFocus();
        QTRY_VERIFY(question->hasActiveFocus());
        QTest::keyClick(window, Qt::Key_Z);
        QTest::keyClick(window, Qt::Key_0);
        for (const auto key : {Qt::Key_H, Qt::Key_J, Qt::Key_K, Qt::Key_L})
            QTest::keyClick(window, key);
        QCOMPARE(question->property("text").toString(), QStringLiteral("z0hjkl"));
        QVERIFY(toolbar->isVisible());


        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
    }

    void windowShowsAServiceFailure() {
        qmlWarnings.clear();
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), QStringLiteral("http://example.com:8765")), {},
                                    dir.path());
        controller.setReadinessTimeout(1500);
        Theme theme(dir.path());

        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(!controller.error().isEmpty(), 3000);
        QQuickItem *error = item(window->contentItem(), QStringLiteral("error"));
        QVERIFY(error);
        QTRY_VERIFY(error->isVisible());
        QVERIFY(error->property("text").toString().contains(QStringLiteral("dirección inválida")));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
    }

    void executesAgentActionsFromAsk() {
        FakeService service;
        service.addBook(syntheticBook(QStringLiteral("other"), QStringLiteral("Otro Libro")));
        service.searchHits = QJsonArray{
            QJsonObject{{QStringLiteral("fragment_idx"), 2},
                        {QStringLiteral("page"), 2},
                        {QStringLiteral("snippet"), QStringLiteral("Tercera <mark>frase</mark>")}}
        };
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        service.askPayload = QJsonDocument(QJsonObject{
            {QStringLiteral("answer"), QStringLiteral("Listo.")},
            {QStringLiteral("actions"), QJsonArray{
                QJsonObject{{QStringLiteral("type"), QStringLiteral("go_to_page")},
                            {QStringLiteral("page"), 2}},
                QJsonObject{{QStringLiteral("type"), QStringLiteral("set_speed")},
                            {QStringLiteral("rate"), 1.5}},
                QJsonObject{{QStringLiteral("type"), QStringLiteral("search")},
                            {QStringLiteral("query"), QStringLiteral("frase")}},
                QJsonObject{{QStringLiteral("type"), QStringLiteral("playback")},
                            {QStringLiteral("command"), QStringLiteral("play")}}
            }}
        }).toJson(QJsonDocument::Compact);

        controller.ask(QStringLiteral("andá a la página 2 a 1.5x"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.position(), 2, 3000);
        QCOMPARE(controller.page(), 2);
        QCOMPARE(controller.playbackSpeed(), 1.5);
        QTRY_COMPARE_WITH_TIMEOUT(controller.searchResults().size(), 1, 3000);
        QCOMPARE(controller.mode(), QStringLiteral("reading"));
        QTRY_COMPARE_WITH_TIMEOUT(service.configPosts, 1, 3000);
        QCOMPARE(service.lastPostedSpeed, 1.5);

        // open_book action
        service.askPayload = QJsonDocument(QJsonObject{
            {QStringLiteral("answer"), QStringLiteral("Abriendo.")},
            {QStringLiteral("actions"), QJsonArray{
                QJsonObject{{QStringLiteral("type"), QStringLiteral("open_book")},
                            {QStringLiteral("book_id"), QStringLiteral("other")}}
            }}
        }).toJson(QJsonDocument::Compact);
        controller.ask(QStringLiteral("abrí otro libro"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("other"), 3000);
        controller.stop();
    }

    void managesAnnotationsTocSearchAndSpeed() {
        FakeService service;
        service.tocList = QJsonArray{
            QJsonObject{{QStringLiteral("title"), QStringLiteral("Capítulo 1")}, {QStringLiteral("page"), 1}, {QStringLiteral("level"), 0}},
            QJsonObject{{QStringLiteral("title"), QStringLiteral("Capítulo 2")}, {QStringLiteral("page"), 2}, {QStringLiteral("level"), 0}}
        };
        service.searchHits = QJsonArray{
            QJsonObject{{QStringLiteral("fragment_idx"), 2}, {QStringLiteral("page"), 2}, {QStringLiteral("snippet"), QStringLiteral("Tercera frase")}}
        };
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.toc().size(), 2, 3000);

        controller.addAnnotation(QStringLiteral("Idea clave"), QStringLiteral("cyan"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 1, 3000);
        const QString aid = controller.annotations().first().toMap().value(QStringLiteral("id")).toString();
        QVERIFY(!aid.isEmpty());
        QCOMPARE(controller.annotations().first().toMap().value(QStringLiteral("color")).toString(),
                 QStringLiteral("cyan"));

        controller.exportAnnotationsMarkdown();
        QTRY_VERIFY_WITH_TIMEOUT(controller.exportedMarkdown().contains(QStringLiteral("# Notas")), 3000);

        controller.deleteAnnotation(aid);
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 0, 3000);

        controller.searchBook(QStringLiteral("tercera"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.searchResults().size(), 1, 3000);
        controller.goToPage(2);
        QCOMPARE(controller.page(), 2);

        controller.setPlaybackSpeed(3.0);
        QCOMPARE(controller.playbackSpeed(), 2.0);
        controller.setPlaybackSpeed(0.1);
        QCOMPARE(controller.playbackSpeed(), 0.75);
        controller.cyclePlaybackSpeed();
        QCOMPARE(controller.playbackSpeed(), 1.0);
        controller.stop();
    }

    void prefetchesAdjacentPdfPages() {
        FakeService service;
        auto pdf = demoBook();
        pdf[QStringLiteral("kind")] = QStringLiteral("pdf");
        pdf[QStringLiteral("pages")] = 3;
        service.book = QJsonDocument(pdf).toJson(QJsonDocument::Compact);
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        // On page 1 of 3, speculative prefetch should warm page 2.
        QTRY_VERIFY_WITH_TIMEOUT(service.requestedPages.contains(2), 3000);
        // Move to page 2 -> should prefetch page 3 and page 1.
        controller.goToPage(2);
        QTRY_VERIFY_WITH_TIMEOUT(service.requestedPages.contains(3), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(service.requestedPages.contains(1), 3000);
        controller.stop();
    }

    void studyDrawerOpensWithCtrlFAndShowsNoWarnings() {
        qmlWarnings.clear();
        FakeService service;
        auto pdf = demoBook();
        pdf[QStringLiteral("kind")] = QStringLiteral("pdf");
        service.book = QJsonDocument(pdf).toJson(QJsonDocument::Compact);
        service.annotationsList = QJsonArray{
            QJsonObject{
                {QStringLiteral("id"), QStringLiteral("a1")},
                {QStringLiteral("fragment_idx"), 0},
                {QStringLiteral("page"), 1},
                {QStringLiteral("quote"), QStringLiteral("Primera frase de prueba.")},
                {QStringLiteral("note"), QStringLiteral("Importante")},
                {QStringLiteral("color"), QStringLiteral("yellow")},
                {QStringLiteral("rect_json"), QStringLiteral("{\"locatable\":true,\"x\":10,\"y\":10,\"width\":100,\"height\":30,\"imageWidth\":1160,\"imageHeight\":1500}")}
            }
        };
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 1, 3000);

        auto *drawer = item(window->contentItem(), QStringLiteral("studyDrawer"));
        QVERIFY(drawer);
        QVERIFY(!drawer->isVisible());
        QTest::keyClick(window, Qt::Key_F, Qt::ControlModifier);
        QTRY_VERIFY_WITH_TIMEOUT(drawer->isVisible(), 3000);
        QCOMPARE(window->property("studyTab").toInt(), 2);
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void pageImageCacheEnforcesByteBudgetAndBenchmark() {
        QImage img(50, 50, QImage::Format_ARGB32); // 10,000 bytes
        img.fill(Qt::white);
        const qsizetype singleBytes = img.sizeInBytes();
        QVERIFY(singleBytes > 0);

        PageImageCache cache(singleBytes * 2 + 512);
        QVERIFY(cache.insert(QStringLiteral("p1"), img));
        QVERIFY(cache.insert(QStringLiteral("p2"), img));
        QCOMPARE(cache.count(), 2);
        QVERIFY(cache.insert(QStringLiteral("p3"), img));
        QCOMPARE(cache.count(), 2);
        QVERIFY(cache.bytesUsed() <= cache.maxBytes());
        QVERIFY(!cache.contains(QStringLiteral("p1")));
        QVERIFY(cache.contains(QStringLiteral("p2")));
        QVERIFY(cache.contains(QStringLiteral("p3")));

        // Oversized single image (> maxBytes / 2) is rejected
        QImage huge(200, 200, QImage::Format_ARGB32);
        huge.fill(Qt::black);
        QVERIFY(!cache.insert(QStringLiteral("huge"), huge));

        // 1000 LRU lookups benchmark
        QElapsedTimer timer;
        timer.start();
        for (int i = 0; i < 1000; ++i) {
            const QString key = (i % 2 == 0) ? QStringLiteral("p2") : QStringLiteral("p3");
            QVERIFY(!cache.get(key).isNull());
        }
        const qint64 elapsedMs = timer.elapsed();
        qInfo("PageImageCache 1000 LRU hits: %lld ms", static_cast<long long>(elapsedMs));
        QVERIFY(elapsedMs < 50);
    }

    void smartJumpAndJumpBackStack() {
        FakeService service;
        const QJsonObject pdfBook{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Muestra PDF")},
            {QStringLiteral("kind"), QStringLiteral("pdf")},
            {QStringLiteral("pages"), 3},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Ver Figura 2 para el resultado.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Desarrollo intermedio.")}},
                QJsonObject{{QStringLiteral("page"), 3}, {QStringLiteral("text"), QStringLiteral("Figura 2: curva sigmoide.")}},
            }},
        };
        service.book = QJsonDocument(pdfBook).toJson(QJsonDocument::Compact);
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QVERIFY(!controller.canJumpBack());

        QVERIFY(controller.smartJump());
        QCOMPARE(controller.position(), 2);
        QVERIFY(controller.canJumpBack());
        QCOMPARE(controller.jumpDepth(), 1);

        controller.jumpBack();
        QCOMPARE(controller.position(), 0);
        QVERIFY(!controller.canJumpBack());
        controller.stop();
    }

    void einkAutocropAndRenderQueryParams() {
        FakeService service;
        const QJsonObject pdfBook{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Muestra PDF")},
            {QStringLiteral("kind"), QStringLiteral("pdf")},
            {QStringLiteral("pages"), 3},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Página uno.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Página dos.")}},
                QJsonObject{{QStringLiteral("page"), 3}, {QStringLiteral("text"), QStringLiteral("Página tres.")}},
            }},
        };
        service.book = QJsonDocument(pdfBook).toJson(QJsonDocument::Compact);
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        controller.toggleEinkMode();
        QVERIFY(controller.einkMode());
        QVERIFY(controller.pageImageUrl().toString().contains(QStringLiteral("format=eink")));

        controller.toggleAutocrop();
        QVERIFY(controller.autocrop());
        QVERIFY(controller.pageImageUrl().toString().contains(QStringLiteral("crop=1")));
        // Restore persisted preferences so subsequent tests start clean.
        controller.toggleEinkMode();
        controller.toggleAutocrop();
        QVERIFY(!controller.einkMode());
        QVERIFY(!controller.autocrop());
        controller.stop();
    }

    void goToPageDialogOpensWithCtrlGAndJumps() {
        qmlWarnings.clear();
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QCOMPARE(controller.page(), 1);

        auto *dialog = window->findChild<QObject *>(QStringLiteral("goToPageDialog"));
        QVERIFY(dialog);
        QVERIFY(!dialog->property("opened").toBool());

        QTest::keyClick(window, Qt::Key_G, Qt::ControlModifier);
        QTRY_VERIFY_WITH_TIMEOUT(dialog->property("opened").toBool(), 3000);

        auto *input = dialog->findChild<QQuickItem *>(QStringLiteral("goToPageInput"));
        if (!input)
            input = dialog->property("contentItem").value<QQuickItem *>();
        QVERIFY(input);
        input->setProperty("text", QStringLiteral("2"));
        input->forceActiveFocus();
        QTest::keyClick(window, Qt::Key_Return);

        QTRY_COMPARE_WITH_TIMEOUT(controller.page(), 2, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(!dialog->property("opened").toBool(), 3000);
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void typingInQuestionFieldDoesNotTriggerGlobalShortcuts() {
        qmlWarnings.clear();
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        auto *question = item(window->contentItem(), QStringLiteral("question"));
        auto *help = window->findChild<QObject *>(QStringLiteral("help"));
        QVERIFY(question);
        QVERIFY(help);

        question->forceActiveFocus();
        QTRY_VERIFY(question->hasActiveFocus());
        for (const QChar ch : QStringLiteral("que paso?"))
            QTest::keyClick(window, static_cast<Qt::Key>(ch.toUpper().unicode()), Qt::NoModifier);
        QCOMPARE(help->property("opened").toBool(), false);
        QCOMPARE(controller.mode(), QStringLiteral("paused"));
        QVERIFY(!question->property("text").toString().isEmpty());

        // Verify clearError, clearAnswer, and ollama provider selection
        controller.clearError();
        controller.clearAnswer();
        controller.setProvider(QStringLiteral("ollama"));
        QCOMPARE(controller.provider(), QStringLiteral("ollama"));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void readingThemeAndTypographyClampAndPersist() {
        {
            Controller controller;
            QCOMPARE(controller.readingTheme(), QStringLiteral("dark"));
            QCOMPARE(controller.readingFontSize(), 26);
            QVERIFY(qAbs(controller.readingLineHeight() - 1.35) < 0.001);

            controller.setReadingTheme(QStringLiteral("sepia"));
            QCOMPARE(controller.readingTheme(), QStringLiteral("sepia"));
            controller.setReadingTheme(QStringLiteral("invalid-theme"));
            QCOMPARE(controller.readingTheme(), QStringLiteral("dark"));
            controller.setReadingTheme(QStringLiteral("paper"));
            QCOMPARE(controller.readingTheme(), QStringLiteral("paper"));

            controller.setReadingFontSize(10);
            QCOMPARE(controller.readingFontSize(), 18);
            controller.setReadingFontSize(50);
            QCOMPARE(controller.readingFontSize(), 36);
            controller.setReadingFontSize(30);
            QCOMPARE(controller.readingFontSize(), 30);

            controller.setReadingLineHeight(0.5);
            QVERIFY(qAbs(controller.readingLineHeight() - 1.15) < 0.001);
            controller.setReadingLineHeight(3.0);
            QVERIFY(qAbs(controller.readingLineHeight() - 1.85) < 0.001);
            controller.setReadingLineHeight(1.6);
            QVERIFY(qAbs(controller.readingLineHeight() - 1.6) < 0.001);

            QCOMPARE(controller.readingFontFamily(), QStringLiteral("sans"));
            controller.setReadingFontFamily(QStringLiteral("serif"));
            QCOMPARE(controller.readingFontFamily(), QStringLiteral("serif"));
            controller.setReadingFontFamily(QStringLiteral("invalid-font"));
            QCOMPARE(controller.readingFontFamily(), QStringLiteral("sans"));
            controller.setReadingFontFamily(QStringLiteral("mono"));
            QCOMPARE(controller.readingFontFamily(), QStringLiteral("mono"));

            QCOMPARE(controller.readingWidthCh(), 64);
            controller.setReadingWidthCh(20);
            QCOMPARE(controller.readingWidthCh(), 40);
            controller.setReadingWidthCh(200);
            QCOMPARE(controller.readingWidthCh(), 120);
            controller.setReadingWidthCh(54);
            QCOMPARE(controller.readingWidthCh(), 54);
            controller.setReadingWidthCh(78);
            QCOMPARE(controller.readingWidthCh(), 78);

            QCOMPARE(controller.readingAlign(), QStringLiteral("left"));
            controller.setReadingAlign(QStringLiteral("justify"));
            QCOMPARE(controller.readingAlign(), QStringLiteral("justify"));
            controller.setReadingAlign(QStringLiteral("center"));
            QCOMPARE(controller.readingAlign(), QStringLiteral("left"));
            controller.setReadingAlign(QStringLiteral("justify"));
            QCOMPARE(controller.readingAlign(), QStringLiteral("justify"));
        }

        // Verify persistence across Controller instances
        {
            Controller restored;
            QCOMPARE(restored.readingTheme(), QStringLiteral("paper"));
            QCOMPARE(restored.readingFontSize(), 30);
            QVERIFY(qAbs(restored.readingLineHeight() - 1.6) < 0.001);
            QCOMPARE(restored.readingFontFamily(), QStringLiteral("mono"));
            QCOMPARE(restored.readingWidthCh(), 78);
            QCOMPARE(restored.readingAlign(), QStringLiteral("justify"));

            // Restore defaults so subsequent tests start clean
            restored.setReadingTheme(QStringLiteral("dark"));
            restored.setReadingFontSize(26);
            restored.setReadingLineHeight(1.35);
            restored.setReadingFontFamily(QStringLiteral("sans"));
            restored.setReadingWidthCh(64);
            restored.setReadingAlign(QStringLiteral("left"));
            QCOMPARE(restored.readingTheme(), QStringLiteral("dark"));
            QCOMPARE(restored.readingFontSize(), 26);
            QVERIFY(qAbs(restored.readingLineHeight() - 1.35) < 0.001);
            QCOMPARE(restored.readingFontFamily(), QStringLiteral("sans"));
            QCOMPARE(restored.readingWidthCh(), 64);
            QCOMPARE(restored.readingAlign(), QStringLiteral("left"));
        }
    }

    void readingTypographyUpdatesTextViewBindings() {
        qmlWarnings.clear();
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);
        window->resize(1200, 700);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        auto *readingColumn = item(window->contentItem(), QStringLiteral("readingColumn"));
        auto *fragment = item(window->contentItem(), QStringLiteral("fragment"));
        QVERIFY(readingColumn && fragment);

        controller.setReadingFontFamily(QStringLiteral("serif"));
        QTRY_COMPARE_WITH_TIMEOUT(fragment->property("font").value<QFont>().family(), QStringLiteral("serif"), 3000);
        controller.setReadingFontFamily(QStringLiteral("mono"));
        QTRY_COMPARE_WITH_TIMEOUT(fragment->property("font").value<QFont>().family(), QStringLiteral("monospace"), 3000);
        controller.setReadingFontFamily(QStringLiteral("sans"));
        QTRY_COMPARE_WITH_TIMEOUT(fragment->property("font").value<QFont>().family(), QStringLiteral("sans-serif"), 3000);

        controller.setReadingWidthCh(54);
        QTRY_VERIFY_WITH_TIMEOUT(readingColumn->width() > 0, 3000);
        const qreal narrowWidth = readingColumn->width();
        controller.setReadingWidthCh(64);
        QTRY_VERIFY_WITH_TIMEOUT(readingColumn->width() > narrowWidth, 3000);
        const qreal mediumWidth = readingColumn->width();
        controller.setReadingWidthCh(78);
        QTRY_VERIFY_WITH_TIMEOUT(readingColumn->width() > mediumWidth, 3000);

        controller.setReadingAlign(QStringLiteral("justify"));
        QTRY_COMPARE_WITH_TIMEOUT(fragment->property("horizontalAlignment").toInt(), int(Qt::AlignJustify), 3000);
        controller.setReadingAlign(QStringLiteral("left"));
        QTRY_COMPARE_WITH_TIMEOUT(fragment->property("horizontalAlignment").toInt(), int(Qt::AlignLeft), 3000);

        auto *settingsDialog = window->findChild<QObject *>(QStringLiteral("settingsDialog"));
        QVERIFY(settingsDialog);
        QMetaObject::invokeMethod(settingsDialog, "open");
        QTRY_VERIFY_WITH_TIMEOUT(settingsDialog->property("opened").toBool(), 3000);
        auto *settingsContent = settingsDialog->property("contentItem").value<QQuickItem *>();
        QVERIFY(settingsContent);
        QVERIFY(item(settingsContent, QStringLiteral("readingFontFamilySelector")));
        QVERIFY(item(settingsContent, QStringLiteral("readingWidthSelector")));
        QVERIFY(item(settingsContent, QStringLiteral("readingAlignSelector")));

        controller.setReadingFontFamily(QStringLiteral("sans"));
        controller.setReadingWidthCh(64);
        controller.setReadingAlign(QStringLiteral("left"));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void commandPaletteOpensWithCtrlKAndExecutesAction() {
        qmlWarnings.clear();
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        controller.setReadingTheme(QStringLiteral("dark"));

        auto *dialog = window->findChild<QObject *>(QStringLiteral("commandPaletteDialog"));
        QVERIFY(dialog);
        QVERIFY(!dialog->property("opened").toBool());

        QTest::keyClick(window, Qt::Key_K, Qt::ControlModifier);
        QTRY_VERIFY_WITH_TIMEOUT(dialog->property("opened").toBool(), 3000);

        auto *input = dialog->findChild<QQuickItem *>(QStringLiteral("commandPaletteInput"));
        QVERIFY(input);
        input->setProperty("text", QStringLiteral("sepia"));
        input->forceActiveFocus();
        QTest::keyClick(window, Qt::Key_Return);

        QTRY_COMPARE_WITH_TIMEOUT(controller.readingTheme(), QStringLiteral("sepia"), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(!dialog->property("opened").toBool(), 3000);

        // Restore default theme so subsequent tests start clean
        controller.setReadingTheme(QStringLiteral("dark"));
        QCOMPARE(controller.readingTheme(), QStringLiteral("dark"));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void importBookPathValidatesAndImportsFileUrls() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        const QString pdfPath = dir.path() + QStringLiteral("/sample.pdf");
        QVERIFY(write(pdfPath, "%PDF-1.4\n"));
        const QString txtPath = dir.path() + QStringLiteral("/notes.txt");
        QVERIFY(write(txtPath, "hello"));

        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        controller.importBookPath(QStringLiteral("   "));
        QVERIFY(controller.error().contains(QStringLiteral("inválida")));
        QCOMPARE(service.importPosts, 0);

        controller.importBookPath(txtPath);
        QVERIFY(controller.error().contains(QStringLiteral("PDF o EPUB")));
        QCOMPARE(service.importPosts, 0);

        controller.importBookPath(QUrl::fromLocalFile(pdfPath).toString());
        QTRY_COMPARE_WITH_TIMEOUT(service.importPosts, 1, 3000);
        QCOMPARE(service.lastImportName, QByteArray("sample.pdf"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("imported-book"), 3000);
        controller.stop();
    }

    void bookmarkAndQuickHighlightShortcutsWork() {
        qmlWarnings.clear();
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        auto *dropArea = window->findChild<QQuickItem *>(QStringLiteral("fileDropArea"));
        QVERIFY(dropArea);

        window->setProperty("selectedNoteColor", QStringLiteral("green"));
        QTest::keyClick(window, Qt::Key_M);
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsPosts, 1, 3000);
        QCOMPARE(service.annotationsList.at(0).toObject().value(QStringLiteral("color")).toString(),
                 QStringLiteral("cyan"));
        QCOMPARE(service.annotationsList.at(0).toObject().value(QStringLiteral("note")).toString(),
                 QStringLiteral("Marcador · Pág. 1"));

        QTest::keyClick(window, Qt::Key_H, Qt::ShiftModifier);
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsPosts, 2, 3000);
        QCOMPARE(service.annotationsList.at(1).toObject().value(QStringLiteral("color")).toString(),
                 QStringLiteral("green"));
        QCOMPARE(service.annotationsList.at(1).toObject().value(QStringLiteral("note")).toString(),
                 QString());

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void statsHeartbeatPostsPayloadAndStopFlushesDirtyProgress() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        controller.setStatsHeartbeatInterval(60);
        QTRY_VERIFY_WITH_TIMEOUT(service.statsPosts >= 1, 3000);
        QCOMPARE(service.lastStatsPayload.value(QStringLiteral("device_id")).toString(),
                 QStringLiteral("pc-qt6"));
        QCOMPARE(service.lastStatsPayload.value(QStringLiteral("platform")).toString(),
                 QStringLiteral("linux-qt6"));
        const QJsonArray books = service.lastStatsPayload.value(QStringLiteral("books")).toArray();
        QCOMPARE(books.size(), 1);
        QCOMPARE(books.at(0).toObject().value(QStringLiteral("book_id")).toString(),
                 QStringLiteral("demo"));
        QCOMPARE(books.at(0).toObject().value(QStringLiteral("current_page")).toInt(), 1);

        // Seek and immediately stop before the 250ms debounce fires; stopServer must flush progress.
        controller.seek(2);
        controller.stop();
        QTRY_COMPARE_WITH_TIMEOUT(service.progressPosition, 2, 3000);
    }

    void helpPopupFitsWithinMinimumWindowHeight() {
        qmlWarnings.clear();
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        window->resize(560, 420);
        QTRY_COMPARE(window->width(), 560);
        QTRY_COMPARE(window->height(), 420);

        auto *help = window->findChild<QObject *>(QStringLiteral("help"));
        QVERIFY(help);
        QVERIFY(!help->property("opened").toBool());

        QTest::keyClick(window, Qt::Key_Question);
        QTRY_VERIFY_WITH_TIMEOUT(help->property("opened").toBool(), 3000);

        QTRY_VERIFY(help->property("height").toDouble() > 0.0);
        QVERIFY2(help->property("height").toDouble() <= window->height(),
                 qPrintable(QStringLiteral("help height %1 > window height %2")
                                .arg(help->property("height").toDouble())
                                .arg(window->height())));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void commandPaletteRestoresFocusAndFiltersDynamicItems() {
        qmlWarnings.clear();
        FakeService service;
        service.addBook(syntheticBook(QStringLiteral("libro2"), QStringLiteral("Física Cuántica")));
        service.tocList = QJsonArray{
            QJsonObject{{QStringLiteral("title"), QStringLiteral("Capítulo Especial")},
                        {QStringLiteral("page"), 2},
                        {QStringLiteral("level"), 0}}
        };
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 2, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.toc().size(), 1, 3000);

        auto *question = item(window->contentItem(), QStringLiteral("question"));
        auto *dialog = window->findChild<QObject *>(QStringLiteral("commandPaletteDialog"));
        auto *goToDialog = window->findChild<QObject *>(QStringLiteral("goToPageDialog"));
        QVERIFY(question);
        QVERIFY(dialog);
        QVERIFY(goToDialog);

        question->forceActiveFocus();
        QTRY_VERIFY(question->hasActiveFocus());

        QTest::keyClick(window, Qt::Key_K, Qt::ControlModifier);
        QTRY_VERIFY_WITH_TIMEOUT(dialog->property("opened").toBool(), 3000);

        auto *input = dialog->findChild<QQuickItem *>(QStringLiteral("commandPaletteInput"));
        auto *list = dialog->findChild<QQuickItem *>(QStringLiteral("commandPaletteList"));
        QVERIFY(input);
        QVERIFY(list);
        QTRY_VERIFY(list->property("count").toInt() > 2);

        const QVariantList model = list->property("model").toList();
        bool hasBook = false;
        bool hasToc = false;
        for (const QVariant &entry : model) {
            const QString label = entry.toMap().value(QStringLiteral("label")).toString();
            if (label.contains(QStringLiteral("Física Cuántica")))
                hasBook = true;
            if (label.contains(QStringLiteral("Capítulo Especial")))
                hasToc = true;
        }
        QVERIFY2(hasBook, "Expected dynamic library book item in commandPaletteList");
        QVERIFY2(hasToc, "Expected dynamic TOC chapter item in commandPaletteList");

        // Down/Up moves selection
        QCOMPARE(list->property("currentIndex").toInt(), 0);
        QTest::keyClick(window, Qt::Key_Down);
        QTRY_COMPARE(list->property("currentIndex").toInt(), 1);
        QTest::keyClick(window, Qt::Key_Up);
        QTRY_COMPARE(list->property("currentIndex").toInt(), 0);

        // Escape closes palette and restores priorFocusItem (question)
        QTest::keyClick(window, Qt::Key_Escape);
        QTRY_VERIFY_WITH_TIMEOUT(!dialog->property("opened").toBool(), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(question->hasActiveFocus(), 3000);

        // stealsFocus command (Ctrl+G) must not restore focus back to question
        QTest::keyClick(window, Qt::Key_K, Qt::ControlModifier);
        QTRY_VERIFY_WITH_TIMEOUT(dialog->property("opened").toBool(), 3000);
        input->setProperty("text", QStringLiteral("ir a página"));
        input->forceActiveFocus();
        QTRY_VERIFY(list->property("count").toInt() >= 1);
        QTest::keyClick(window, Qt::Key_Return);
        QTRY_VERIFY_WITH_TIMEOUT(!dialog->property("opened").toBool(), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(goToDialog->property("opened").toBool(), 3000);
        auto *goToInput = goToDialog->findChild<QQuickItem *>(QStringLiteral("goToPageInput"));
        if (!goToInput)
            goToInput = goToDialog->property("contentItem").value<QQuickItem *>();
        QVERIFY(goToInput);
        QTRY_VERIFY_WITH_TIMEOUT(goToInput->hasActiveFocus(), 3000);
        QVERIFY(!question->hasActiveFocus());

        QTest::keyClick(window, Qt::Key_Escape);
        QTRY_VERIFY_WITH_TIMEOUT(!goToDialog->property("opened").toBool(), 3000);
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void studyDrawerSearchClickNoteDeleteAndMemoryEmptyState() {
        qmlWarnings.clear();
        FakeService service;
        service.searchHits = QJsonArray{
            QJsonObject{{QStringLiteral("fragment_idx"), 2},
                        {QStringLiteral("page"), 2},
                        {QStringLiteral("snippet"), QStringLiteral("Tercera <mark>frase</mark>")}}
        };
        service.annotationsList = QJsonArray{
            QJsonObject{{QStringLiteral("id"), QStringLiteral("a1")},
                        {QStringLiteral("fragment_idx"), 1},
                        {QStringLiteral("page"), 1},
                        {QStringLiteral("quote"), QStringLiteral("Segunda frase de prueba.")},
                        {QStringLiteral("note"), QStringLiteral("Nota clave")},
                        {QStringLiteral("color"), QStringLiteral("yellow")}}
        };
        service.devicesList = QJsonArray{
            QJsonObject{{QStringLiteral("device_id"), QStringLiteral("tablet")},
                        {QStringLiteral("name"), QStringLiteral("Mi Tablet")},
                        {QStringLiteral("pending_queue"), 1}}
        };
        service.memoryHits = QJsonArray{};
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 1, 3000);

        auto *drawer = item(window->contentItem(), QStringLiteral("studyDrawer"));
        QVERIFY(drawer);
        QTest::keyClick(window, Qt::Key_F, Qt::ControlModifier);
        QTRY_VERIFY_WITH_TIMEOUT(drawer->isVisible(), 3000);
        QCOMPARE(window->property("studyTab").toInt(), 2);

        // Tab 2: searchInput typing & result click
        auto *searchInput = item(drawer, QStringLiteral("searchInput"));
        auto *searchList = item(drawer, QStringLiteral("searchList"));
        QVERIFY(searchInput);
        QVERIFY(searchList);
        searchInput->setProperty("text", QStringLiteral("tercera"));
        searchInput->forceActiveFocus();
        QTest::keyClick(window, Qt::Key_Return);
        QTRY_COMPARE_WITH_TIMEOUT(controller.searchResults().size(), 1, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(searchList->property("count").toInt(), 1, 3000);

        QQuickItem *searchDelegate = nullptr;
        QTRY_VERIFY_WITH_TIMEOUT(QMetaObject::invokeMethod(
            searchList, "itemAtIndex", Qt::DirectConnection,
            Q_RETURN_ARG(QQuickItem *, searchDelegate), Q_ARG(int, 0)) && searchDelegate != nullptr, 3000);
        const QPointF searchPt = searchDelegate->mapToScene(QPointF(searchDelegate->width() * 0.5, searchDelegate->height() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, searchPt.toPoint());
        QTRY_COMPARE_WITH_TIMEOUT(controller.position(), 2, 3000);

        // Tab 0: note click-to-seek and delete button
        window->setProperty("studyTab", 0);
        auto *notesList = item(drawer, QStringLiteral("notesList"));
        QVERIFY(notesList);
        QTRY_COMPARE_WITH_TIMEOUT(notesList->property("count").toInt(), 1, 3000);

        QQuickItem *noteDelegate = nullptr;
        QTRY_VERIFY_WITH_TIMEOUT(QMetaObject::invokeMethod(
            notesList, "itemAtIndex", Qt::DirectConnection,
            Q_RETURN_ARG(QQuickItem *, noteDelegate), Q_ARG(int, 0)) && noteDelegate != nullptr, 3000);
        const QPointF noteClickPt = noteDelegate->mapToScene(QPointF(24, noteDelegate->height() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, noteClickPt.toPoint());
        QTRY_COMPARE_WITH_TIMEOUT(controller.position(), 1, 3000);

        QQuickItem *deleteBtn = nullptr;
        std::function<QQuickItem *(QQuickItem *)> findDelete = [&](QQuickItem *root) -> QQuickItem * {
            for (QQuickItem *child : root->childItems()) {
                if (child->property("text").toString() == QStringLiteral("×"))
                    return child;
                if (QQuickItem *found = findDelete(child))
                    return found;
            }
            return nullptr;
        };
        deleteBtn = findDelete(noteDelegate);
        QVERIFY(deleteBtn);
        const QPointF delPt = deleteBtn->mapToScene(QPointF(deleteBtn->width() * 0.5, deleteBtn->height() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, delPt.toPoint());
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsDeletes, 1, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 0, 3000);

        // Tab 3: memoryInput empty search shows empty state instead of falling back to devices
        window->setProperty("studyTab", 3);
        auto *memoryInput = item(drawer, QStringLiteral("memoryInput"));
        auto *memoryList = item(drawer, QStringLiteral("memoryList"));
        auto *memoryEmptyLabel = item(drawer, QStringLiteral("memoryEmptyLabel"));
        QVERIFY(memoryInput);
        QVERIFY(memoryList);
        QVERIFY(memoryEmptyLabel);
        QTRY_COMPARE_WITH_TIMEOUT(controller.devices().size(), 1, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(memoryList->property("count").toInt(), 1, 3000);

        memoryInput->setProperty("text", QStringLiteral("inexistente"));
        memoryInput->forceActiveFocus();
        QTest::keyClick(window, Qt::Key_Return);
        QTRY_COMPARE_WITH_TIMEOUT(memoryList->property("count").toInt(), 0, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(memoryEmptyLabel->isVisible(), 3000);
        QVERIFY(memoryEmptyLabel->property("text").toString().contains(QStringLiteral("inexistente")));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void globalSearchOmitsBookIdAndRendersCrossBookResult() {
        qmlWarnings.clear();
        FakeService service;
        service.addBook(QJsonObject{
            {QStringLiteral("id"), QStringLiteral("quantum")},
            {QStringLiteral("title"), QStringLiteral("Mecánica Cuántica")},
            {QStringLiteral("kind"), QStringLiteral("pdf")},
            {QStringLiteral("pages"), 3},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Intro cuántica.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Principio de incertidumbre.")}},
                QJsonObject{{QStringLiteral("page"), 3}, {QStringLiteral("text"), QStringLiteral("Conclusión cuántica.")}},
            }}
        });
        service.searchHits = QJsonArray{
            QJsonObject{{QStringLiteral("book_id"), QStringLiteral("quantum")},
                        {QStringLiteral("book_title"), QStringLiteral("Mecánica Cuántica")},
                        {QStringLiteral("fragment_idx"), 1},
                        {QStringLiteral("page"), 2},
                        {QStringLiteral("snippet"), QStringLiteral("Principio de <mark>incertidumbre</mark>.")}}
        };
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QVERIFY(!controller.searchAllBooks());

        // Ctrl+Shift+F opens Study Drawer on Search tab with searchAllBooks enabled.
        QTest::keyClick(window, Qt::Key_F, Qt::ControlModifier | Qt::ShiftModifier);
        auto *drawer = item(window->contentItem(), QStringLiteral("studyDrawer"));
        QVERIFY(drawer);
        QTRY_VERIFY_WITH_TIMEOUT(drawer->isVisible(), 3000);
        QCOMPARE(window->property("studyTab").toInt(), 2);
        QVERIFY(controller.searchAllBooks());

        auto *searchInput = item(drawer, QStringLiteral("searchInput"));
        auto *searchList = item(drawer, QStringLiteral("searchList"));
        QVERIFY(searchInput);
        QVERIFY(searchList);
        searchInput->setProperty("text", QStringLiteral("incertidumbre"));
        searchInput->forceActiveFocus();
        QTest::keyClick(window, Qt::Key_Return);

        QTRY_VERIFY_WITH_TIMEOUT(!service.lastSearchQuery.isEmpty(), 3000);
        QVERIFY2(!service.lastSearchQuery.contains(QStringLiteral("book_id=")),
                 qPrintable(QStringLiteral("Expected no book_id in query, got: %1").arg(service.lastSearchQuery)));
        QTRY_COMPARE_WITH_TIMEOUT(searchList->property("count").toInt(), 1, 3000);

        QQuickItem *delegate = nullptr;
        QTRY_VERIFY_WITH_TIMEOUT(QMetaObject::invokeMethod(
            searchList, "itemAtIndex", Qt::DirectConnection,
            Q_RETURN_ARG(QQuickItem *, delegate), Q_ARG(int, 0)) && delegate != nullptr, 3000);
        auto *badge = item(delegate, QStringLiteral("searchResultBookBadge"));
        QVERIFY(badge);
        QCOMPARE(badge->property("text").toString(), QStringLiteral("Mecánica Cuántica"));

        // Clicking cross-book result calls openBookAt() and lands on the target fragment.
        const QPointF clickPt = delegate->mapToScene(QPointF(delegate->width() * 0.5, delegate->height() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, clickPt.toPoint());
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("quantum"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.position(), 1, 3000);
        QCOMPARE(controller.page(), 2);

        // Switching back to book-scoped search includes book_id again.
        service.lastSearchQuery.clear();
        controller.setSearchAllBooks(false);
        QTRY_VERIFY_WITH_TIMEOUT(service.lastSearchQuery.contains(QStringLiteral("book_id=quantum")), 3000);

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void openBookAtJumpsAfterLoadAndWhenAlreadyOpen() {
        FakeService service;
        service.addBook(QJsonObject{
            {QStringLiteral("id"), QStringLiteral("history")},
            {QStringLiteral("title"), QStringLiteral("Historia Antigua")},
            {QStringLiteral("kind"), QStringLiteral("epub")},
            {QStringLiteral("pages"), 3},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Capítulo 1.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Capítulo 2.")}},
                QJsonObject{{QStringLiteral("page"), 3}, {QStringLiteral("text"), QStringLiteral("Capítulo 3.")}},
            }}
        });
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        // Cross-book jump stores pending fragment until loadBook finishes.
        controller.openBookAt(QStringLiteral("history"), 2, 3);
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("history"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.mode(), QStringLiteral("paused"), 3000);
        QCOMPARE(controller.position(), 2);
        QCOMPARE(controller.page(), 3);

        // Same-book openBookAt jumps immediately.
        controller.openBookAt(QStringLiteral("history"), 1, 2);
        QCOMPARE(controller.position(), 1);
        QCOMPARE(controller.page(), 2);
        controller.stop();
    }

    void catalogMetadataParsesAndLibraryDialogOpensWithCtrlLAndClosesWithEscape() {
        qmlWarnings.clear();
        FakeService service;
        auto pdf = demoBook();
        pdf[QStringLiteral("kind")] = QStringLiteral("pdf");
        service.book = QJsonDocument(pdf).toJson(QJsonDocument::Compact);
        service.catalog = QJsonArray{
            QJsonObject{{QStringLiteral("id"), QStringLiteral("demo")},
                        {QStringLiteral("title"), QStringLiteral("Muestra sintética")},
                        {QStringLiteral("kind"), QStringLiteral("pdf")},
                        {QStringLiteral("pages"), 120},
                        {QStringLiteral("position"), 30},
                        {QStringLiteral("percent"), 25.0},
                        {QStringLiteral("cover_url"), QStringLiteral("/books/demo/cover")}},
            QJsonObject{{QStringLiteral("id"), QStringLiteral("nocover")},
                        {QStringLiteral("title"), QStringLiteral("Libro sin portada")},
                        {QStringLiteral("kind"), QStringLiteral("epub")}}
        };
        service.extraBooks.insert(QStringLiteral("nocover"), QJsonDocument(
            syntheticBook(QStringLiteral("nocover"), QStringLiteral("Libro sin portada"), QStringLiteral("epub")))
            .toJson(QJsonDocument::Compact));
        service.tocList = QJsonArray{
            QJsonObject{{QStringLiteral("title"), QStringLiteral("Cap 1")}, {QStringLiteral("page"), 1}},
            QJsonObject{{QStringLiteral("title"), QStringLiteral("Cap 2")}, {QStringLiteral("page"), 2}}
        };
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.library().size(), 2, 3000);

        const QVariantMap first = controller.library().at(0).toMap();
        QCOMPARE(first.value(QStringLiteral("pages")).toInt(), 120);
        QCOMPARE(first.value(QStringLiteral("position")).toInt(), 30);
        QCOMPARE(first.value(QStringLiteral("percent")).toDouble(), 25.0);
        QCOMPARE(first.value(QStringLiteral("cover_url")).toString(),
                 service.url() + QStringLiteral("/books/demo/cover"));

        const QVariantMap second = controller.library().at(1).toMap();
        QCOMPARE(second.value(QStringLiteral("title")).toString(), QStringLiteral("Libro sin portada"));
        QVERIFY(!second.contains(QStringLiteral("cover_url")));

        // 1-finger drag must NEVER pan the reader Flickable (reserved for text selection).
        auto *readerView = item(window->contentItem(), QStringLiteral("readerView"));
        QVERIFY(readerView);
        QCOMPARE(readerView->property("interactive").toBool(), false);

        // Configure multi-line highlight payload and enable followReader before seeking to position 2.
        service.locatePayloads.insert(2, QByteArrayLiteral(
            R"({"locatable":true,"x":100,"y":100,"width":400,"height":80,"imageWidth":1000,"imageHeight":1400,"normRects":[{"x":0.1,"y":0.1,"w":0.4,"h":0.025},{"x":0.1,"y":0.14,"w":0.35,"h":0.025}]})"));
        controller.toggleFollowReader();
        QCOMPARE(controller.followReader(), true);

        // Verify scrubber click-to-seek and chapter ticks
        auto *scrubber = item(window->contentItem(), QStringLiteral("readingScrubber"));
        QVERIFY(scrubber);
        QTRY_COMPARE_WITH_TIMEOUT(controller.toc().size(), 2, 3000);
        QVariant ticksVar;
        QVERIFY(QMetaObject::invokeMethod(window, "scrubberTicks", Q_RETURN_ARG(QVariant, ticksVar)));
        QVERIFY(ticksVar.toList().size() <= 24);
        const QPointF scrubEnd = scrubber->mapToScene(QPointF(scrubber->width() * 0.99, scrubber->height() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, scrubEnd.toPoint());
        QTRY_COMPARE_WITH_TIMEOUT(controller.position(), 2, 3000);

        // Verify read-aloud guide uses subtle neutral wash + accent reading rail (distinct from highlights).
        QTRY_VERIFY_WITH_TIMEOUT(controller.highlight().contains(QStringLiteral("normRects")), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(window->property("highlightStripsModel").toList().size() == 2, 3000);
        auto *hlOverlay = item(window->contentItem(), QStringLiteral("highlightOverlay"));
        QVERIFY(hlOverlay);
        QVERIFY(hlOverlay->isVisible());
        QQuickItem *stripItem = nullptr;
        QTRY_VERIFY_WITH_TIMEOUT((stripItem = item(hlOverlay, QStringLiteral("highlightStrip"))) != nullptr, 3000);
        const QColor stripColor = stripItem->property("color").value<QColor>();
        QVERIFY2(stripColor.alphaF() > 0.03 && stripColor.alphaF() < 0.25,
                 qPrintable(QStringLiteral("Expected subtle neutral reading wash alpha, got %1").arg(stripColor.alphaF())));
        QCOMPARE(stripItem->property("border").value<QObject *>()->property("width").toInt(), 0);
        auto *readingRail = item(hlOverlay, QStringLiteral("pdfReadingRail"));
        QVERIFY(readingRail);
        const QColor railColor = readingRail->property("color").value<QColor>();
        const QColor accent = theme.property("accent").value<QColor>();
        QVERIFY(qAbs(railColor.red() - accent.red()) <= 2);
        QVERIFY(qAbs(railColor.green() - accent.green()) <= 2);
        QVERIFY(qAbs(railColor.blue() - accent.blue()) <= 2);

        // Library dialog opens with Ctrl+L, filters, closes with Escape restoring prior focus,
        // and clicking a book card switches backend.bookId before closing.
        auto *question = item(window->contentItem(), QStringLiteral("question"));
        auto *dialog = window->findChild<QObject *>(QStringLiteral("libraryDialog"));
        QVERIFY(question);
        QVERIFY(dialog);
        question->forceActiveFocus();
        QTRY_VERIFY(question->hasActiveFocus());

        QTest::keyClick(window, Qt::Key_L, Qt::ControlModifier);
        QTRY_VERIFY_WITH_TIMEOUT(dialog->property("opened").toBool(), 3000);

        auto *filterInput = dialog->findChild<QQuickItem *>(QStringLiteral("libraryFilterInput"));
        auto *grid = dialog->findChild<QQuickItem *>(QStringLiteral("libraryGrid"));
        QVERIFY(filterInput);
        QVERIFY(grid);
        QTRY_COMPARE_WITH_TIMEOUT(grid->property("count").toInt(), 2, 3000);
        filterInput->setProperty("text", QStringLiteral("portada"));
        QTRY_COMPARE_WITH_TIMEOUT(grid->property("count").toInt(), 1, 3000);

        QTest::keyClick(window, Qt::Key_Escape);
        QTRY_VERIFY_WITH_TIMEOUT(!dialog->property("opened").toBool(), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(question->hasActiveFocus(), 3000);

        // Re-open, filter to the second book, and click its card to switch books.
        QTest::keyClick(window, Qt::Key_L, Qt::ControlModifier);
        QTRY_VERIFY_WITH_TIMEOUT(dialog->property("opened").toBool(), 3000);
        filterInput->setProperty("text", QStringLiteral("portada"));
        QTRY_COMPARE_WITH_TIMEOUT(grid->property("count").toInt(), 1, 3000);
        const QPointF cardCenter = grid->mapToScene(QPointF(grid->property("cellWidth").toReal() * 0.5,
                                                            grid->property("cellHeight").toReal() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, cardCenter.toPoint());
        QTRY_VERIFY_WITH_TIMEOUT(!dialog->property("opened").toBool(), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(controller.bookId() != QStringLiteral("demo"), 3000);
        QCOMPARE(controller.bookId(), second.value(QStringLiteral("id")).toString());

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void pageImageCacheRejectsStaleGenerationAfterClear() {
        PageImageCache cache(1024 * 1024);
        QImage img(16, 16, QImage::Format_ARGB32);
        img.fill(Qt::red);

        const quint64 gen0 = cache.currentGeneration();
        QVERIFY(cache.insertForGeneration(QStringLiteral("b1/1/0/0"), img, gen0));
        QVERIFY(cache.contains(QStringLiteral("b1/1/0/0")));

        // Verify provider fast path returns exact size without scaling.
        PageImageProvider provider(&cache);
        QSize outSize;
        const QImage hit = provider.requestImage(QStringLiteral("b1/1/0/0"), &outSize, QSize(16, 16));
        QCOMPARE(outSize, QSize(16, 16));
        QCOMPARE(hit.size(), QSize(16, 16));
        QCOMPARE(hit.cacheKey(), img.cacheKey());

        cache.clear();
        QVERIFY(cache.currentGeneration() > gen0);
        QCOMPARE(cache.count(), 0);

        // Stale generation insert must be rejected.
        QVERIFY(!cache.insertForGeneration(QStringLiteral("b1/2/0/0"), img, gen0));
        QVERIFY(!cache.contains(QStringLiteral("b1/2/0/0")));
        QCOMPARE(cache.count(), 0);

        // Current generation insert must succeed.
        const quint64 gen1 = cache.currentGeneration();
        QVERIFY(cache.insertForGeneration(QStringLiteral("b2/1/0/0"), img, gen1));
        QVERIFY(cache.contains(QStringLiteral("b2/1/0/0")));
        QCOMPARE(cache.count(), 1);
    }

    void spreadModePersistsStepsWithCoverOffsetAndRendersTwoPages() {
        qmlWarnings.clear();
        FakeService service;
        service.book = QJsonDocument(QJsonObject{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Libro PDF")},
            {QStringLiteral("kind"), QStringLiteral("pdf")},
            {QStringLiteral("pages"), 6},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Portada")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Página 2")}},
                QJsonObject{{QStringLiteral("page"), 3}, {QStringLiteral("text"), QStringLiteral("Página 3")}},
                QJsonObject{{QStringLiteral("page"), 4}, {QStringLiteral("text"), QStringLiteral("Página 4")}},
                QJsonObject{{QStringLiteral("page"), 5}, {QStringLiteral("text"), QStringLiteral("Página 5")}},
                QJsonObject{{QStringLiteral("page"), 6}, {QStringLiteral("text"), QStringLiteral("Página 6")}},
            }}
        }).toJson(QJsonDocument::Compact);
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);
        window->resize(1000, 700);
        QTRY_COMPARE(window->width(), 1000);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 6, 3000);
        QVERIFY(!controller.spreadMode());

        // Toggle via 'S' shortcut.
        QTest::keyClick(window, Qt::Key_S);
        QTRY_VERIFY_WITH_TIMEOUT(controller.spreadMode(), 3000);

        // Cover offset: page 1 shown alone (right frame hidden).
        auto *rightFrame = item(window->contentItem(), QStringLiteral("pageFrameRight"));
        QVERIFY(rightFrame);
        QVERIFY(!rightFrame->isVisible());

        // Prefetch includes page+1..page+3 (2, 3, 4).
        QTRY_VERIFY_WITH_TIMEOUT(service.requestedPages.contains(2), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(service.requestedPages.contains(3), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(service.requestedPages.contains(4), 3000);

        // Cover-offset stepping forward: 1 -> 2 -> 4 -> 6 -> (stay at 6).
        controller.nextPage();
        QCOMPARE(controller.page(), 2);
        QTRY_VERIFY_WITH_TIMEOUT(rightFrame->isVisible(), 3000);
        QVERIFY(controller.pageImageUrlFor(2).toString().contains(QStringLiteral("/page/2")));
        QVERIFY(controller.pageImageUrlFor(3).toString().contains(QStringLiteral("/page/3")));

        controller.nextPage();
        QCOMPARE(controller.page(), 4);
        controller.nextPage();
        QCOMPARE(controller.page(), 6);
        QTRY_VERIFY_WITH_TIMEOUT(!rightFrame->isVisible(), 3000);
        controller.nextPage();
        QCOMPARE(controller.page(), 6);

        // Stepping backward: 6 -> 4 -> 2 -> 1 -> (stay at 1).
        controller.previousPage();
        QCOMPARE(controller.page(), 4);
        controller.previousPage();
        QCOMPARE(controller.page(), 2);
        controller.previousPage();
        QCOMPARE(controller.page(), 1);
        controller.previousPage();
        QCOMPARE(controller.page(), 1);

        // Verify persistence in QSettings.
        {
            Controller restored;
            QVERIFY(restored.spreadMode());
            restored.setSpreadMode(false);
            QVERIFY(!restored.spreadMode());
        }

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void updateAnnotationPatchesAndRollsBackOnError() {
        qmlWarnings.clear();
        FakeService service;
        service.annotationsList = QJsonArray{
            QJsonObject{{QStringLiteral("id"), QStringLiteral("ann-1")},
                        {QStringLiteral("fragment_idx"), 0},
                        {QStringLiteral("page"), 1},
                        {QStringLiteral("quote"), QStringLiteral("Primera frase de prueba.")},
                        {QStringLiteral("note"), QStringLiteral("Original")},
                        {QStringLiteral("color"), QStringLiteral("yellow")}}
        };
        service.statsGetPayload = QJsonDocument(QJsonObject{
            {QStringLiteral("streak_days"), 4},
            {QStringLiteral("today_seconds"), 600},
            {QStringLiteral("total_books"), 2},
            {QStringLiteral("daily"), QJsonArray{
                QJsonObject{{QStringLiteral("date"), QStringLiteral("2026-12-23")}, {QStringLiteral("seconds"), 0}, {QStringLiteral("pages"), 0}},
                QJsonObject{{QStringLiteral("date"), QStringLiteral("2026-12-24")}, {QStringLiteral("seconds"), 300}, {QStringLiteral("pages"), 2}},
                QJsonObject{{QStringLiteral("date"), QStringLiteral("2026-12-25")}, {QStringLiteral("seconds"), 120}, {QStringLiteral("pages"), 1}},
                QJsonObject{{QStringLiteral("date"), QStringLiteral("2026-12-26")}, {QStringLiteral("seconds"), 420}, {QStringLiteral("pages"), 3}},
                QJsonObject{{QStringLiteral("date"), QStringLiteral("2026-12-27")}, {QStringLiteral("seconds"), 900}, {QStringLiteral("pages"), 6}},
                QJsonObject{{QStringLiteral("date"), QStringLiteral("2026-12-28")}, {QStringLiteral("seconds"), 180}, {QStringLiteral("pages"), 1}},
                QJsonObject{{QStringLiteral("date"), QStringLiteral("2026-12-29")}, {QStringLiteral("seconds"), 600}, {QStringLiteral("pages"), 4}},
            }}
        }).toJson(QJsonDocument::Compact);
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 1, 3000);

        // Optimistic PATCH succeeds and updates note + orange color.
        controller.updateAnnotation(QStringLiteral("ann-1"), QStringLiteral("Editada"), QStringLiteral("orange"));
        QCOMPARE(controller.annotations().at(0).toMap().value(QStringLiteral("note")).toString(),
                 QStringLiteral("Editada"));
        QCOMPARE(controller.annotations().at(0).toMap().value(QStringLiteral("color")).toString(),
                 QStringLiteral("orange"));
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsPatches, 1, 3000);
        QCOMPARE(service.lastAnnotationPatchPath, QByteArray("/books/demo/annotations/ann-1"));
        const QJsonObject patchObj = QJsonDocument::fromJson(service.lastAnnotationPatchBody).object();
        QCOMPARE(patchObj.value(QStringLiteral("note")).toString(), QStringLiteral("Editada"));
        QCOMPARE(patchObj.value(QStringLiteral("color")).toString(), QStringLiteral("orange"));

        // Failing PATCH rolls back optimistic change and sets error.
        service.rejectAnnotationPatch = true;
        controller.updateAnnotation(QStringLiteral("ann-1"), QStringLiteral("Mal cambio"), QStringLiteral("pink"));
        QCOMPARE(controller.annotations().at(0).toMap().value(QStringLiteral("note")).toString(),
                 QStringLiteral("Mal cambio"));
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsPatches, 2, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(
            controller.annotations().at(0).toMap().value(QStringLiteral("note")).toString(),
            QStringLiteral("Editada"), 3000);
        QCOMPARE(controller.annotations().at(0).toMap().value(QStringLiteral("color")).toString(),
                 QStringLiteral("orange"));
        QVERIFY(!controller.error().isEmpty());

        // Verify Sync tab 7-day streak bar renders all 7 days.
        window->setProperty("studyOpen", true);
        window->setProperty("studyTab", 3);
        controller.refreshSyncPanel();
        QTRY_COMPARE_WITH_TIMEOUT(controller.readingStats().value(QStringLiteral("daily")).toList().size(), 7, 3000);
        auto *streakBar = item(window->contentItem(), QStringLiteral("streakBar"));
        QVERIFY(streakBar);
        QTRY_VERIFY_WITH_TIMEOUT(streakBar->isVisible(), 3000);

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void visualHighlightModeSelectsRangeCommitsAndCancelsFirst() {
        qmlWarnings.clear();
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        // rangeText clamps, sorts reversed bounds, and joins cleanly.
        const QString single0 = controller.rangeText(0, 0);
        const QString single1 = controller.rangeText(1, 1);
        const QString joined01 = controller.rangeText(1, -5);
        QCOMPARE(joined01, single0 + QLatin1Char(' ') + single1);

        auto *banner = item(window->contentItem(), QStringLiteral("visualModeBanner"));
        QVERIFY(banner);
        auto *previewLabel = item(banner, QStringLiteral("visualModePreview"));
        QVERIFY(previewLabel);
        QCOMPARE(window->property("visualMode").toBool(), false);
        QCOMPARE(banner->isVisible(), false);

        // Escape cancels visualMode before closing studyDrawer or focusMode.
        window->setProperty("studyOpen", true);
        window->setProperty("focusMode", true);
        QTest::keyClick(window, Qt::Key_V);
        QCOMPARE(window->property("visualMode").toBool(), true);
        QCOMPARE(banner->isVisible(), true);
        QVERIFY(previewLabel->property("text").toString().contains(QStringLiteral("1 fragmento")));
        QTest::keyClick(window, Qt::Key_Escape);
        QCOMPARE(window->property("visualMode").toBool(), false);
        QCOMPARE(banner->isVisible(), false);
        QCOMPARE(window->property("studyOpen").toBool(), true);
        QCOMPARE(window->property("focusMode").toBool(), true);

        // Multi-fragment selection with V -> J -> J -> K -> Y posts combined highlight.
        window->setProperty("focusMode", false);
        window->setProperty("selectedNoteColor", QStringLiteral("pink"));
        QTest::keyClick(window, Qt::Key_V);
        QCOMPARE(window->property("visualMode").toBool(), true);
        QCOMPARE(window->property("visualAnchor").toInt(), 0);
        QCOMPARE(window->property("visualEnd").toInt(), 0);
        const QString preview0 = previewLabel->property("text").toString();
        QVERIFY(preview0.contains(QStringLiteral("1 fragmento")));
        QVERIFY(preview0.contains(single0.left(qMin(12, single0.size()))));

        QTest::keyClick(window, Qt::Key_J);
        QCOMPARE(window->property("visualEnd").toInt(), 1);
        const QString preview01 = previewLabel->property("text").toString();
        QVERIFY(preview01.contains(QStringLiteral("2 fragmentos")));
        QVERIFY(preview01.contains(QStringLiteral("→")));
        QVERIFY(preview01 != preview0);

        QTest::keyClick(window, Qt::Key_J);
        QCOMPARE(window->property("visualEnd").toInt(), 2);
        const QString preview02 = previewLabel->property("text").toString();
        QVERIFY(preview02.contains(QStringLiteral("3 fragmentos")));
        QVERIFY(preview02.contains(QStringLiteral("→")));
        QVERIFY(preview02 != preview01);

        QTest::keyClick(window, Qt::Key_K);
        QCOMPARE(window->property("visualEnd").toInt(), 1);
        QCOMPARE(previewLabel->property("text").toString(), preview01);

        QTest::keyClick(window, Qt::Key_Y);
        QCOMPARE(window->property("visualMode").toBool(), false);
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsPosts, 1, 3000);
        const QJsonObject posted = service.annotationsList.at(0).toObject();
        QCOMPARE(posted.value(QStringLiteral("fragment_idx")).toInt(), 0);
        QCOMPARE(posted.value(QStringLiteral("page")).toInt(), 1);
        QCOMPARE(posted.value(QStringLiteral("color")).toString(), QStringLiteral("pink"));
        QCOMPARE(posted.value(QStringLiteral("quote")).toString(), joined01);
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 1, 3000);

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void smartJumpV2RankingChaptersAndForwardHistory() {
        FakeService service;
        const QJsonObject pdfBook{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Paper Técnico")},
            {QStringLiteral("kind"), QStringLiteral("pdf")},
            {QStringLiteral("pages"), 10},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Introducción según [12] y Figura 2.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("En [12] se menciona este caso.")}},
                QJsonObject{{QStringLiteral("page"), 3}, {QStringLiteral("text"), QStringLiteral("Ver Figura 2 nuevamente.")}},
                QJsonObject{{QStringLiteral("page"), 4}, {QStringLiteral("text"), QStringLiteral("Texto de capítulo uno.")}},
                QJsonObject{{QStringLiteral("page"), 5}, {QStringLiteral("text"), QStringLiteral("Capítulo 2: metodología experimental.")}},
                QJsonObject{{QStringLiteral("page"), 6}, {QStringLiteral("text"), QStringLiteral("Figura 2: diagrama de bloques.")}},
                QJsonObject{{QStringLiteral("page"), 7}, {QStringLiteral("text"), QStringLiteral("Desarrollo intermedio.")}},
                QJsonObject{{QStringLiteral("page"), 8}, {QStringLiteral("text"), QStringLiteral("Más desarrollo.")}},
                QJsonObject{{QStringLiteral("page"), 9}, {QStringLiteral("text"), QStringLiteral("Conclusiones.")}},
                QJsonObject{{QStringLiteral("page"), 10}, {QStringLiteral("text"), QStringLiteral("[12] Autor, J. (2025). Referencia bibliográfica.")}},
            }},
        };
        service.book = QJsonDocument(pdfBook).toJson(QJsonDocument::Compact);
        service.tocList = QJsonArray{
            QJsonObject{{QStringLiteral("title"), QStringLiteral("Capítulo 1: Intro")}, {QStringLiteral("page"), 1}},
            QJsonObject{{QStringLiteral("title"), QStringLiteral("Capítulo 2: Metodología")}, {QStringLiteral("page"), 5}},
        };
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 10, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.toc().size(), 2, 3000);

        QVERIFY(!controller.canJumpBack());
        QVERIFY(!controller.canJumpForward());

        // [12] prefers bibliography definition in last 30% over earlier prose mention at index 1.
        QVERIFY(controller.smartJump(QStringLiteral("Ver [12]")));
        QCOMPARE(controller.position(), 9);
        QVERIFY(controller.canJumpBack());
        QVERIFY(!controller.canJumpForward());

        // jumpBack preserves forward history.
        controller.jumpBack();
        QCOMPARE(controller.position(), 0);
        QVERIFY(!controller.canJumpBack());
        QVERIFY(controller.canJumpForward());

        // jumpForward restores position 9 and back stack.
        controller.jumpForward();
        QCOMPARE(controller.position(), 9);
        QVERIFY(controller.canJumpBack());
        QVERIFY(!controller.canJumpForward());

        // Back again, then a new forward jump clears the forward stack.
        controller.jumpBack();
        QCOMPARE(controller.position(), 0);
        QVERIFY(controller.canJumpForward());

        // Figura 2 prefers caption line "^Figura 2:" (index 5) over prose mention (index 2).
        QVERIFY(controller.smartJump(QStringLiteral("Figura 2")));
        QCOMPARE(controller.position(), 5);
        QVERIFY(controller.canJumpBack());
        QVERIFY(!controller.canJumpForward());

        // capítulo 2 resolves via m_toc to page 5 (index 4).
        QVERIFY(controller.smartJump(QStringLiteral("Ver capítulo 2")));
        QCOMPARE(controller.position(), 4);
        QVERIFY(controller.canJumpBack());
        QVERIFY(!controller.canJumpForward());

        // capitulo 1 (without accent) resolves via m_toc to page 1 (index 0).
        QVERIFY(controller.smartJump(QStringLiteral("capitulo 1")));
        QCOMPARE(controller.position(), 0);

        // Step back and forward verify QML Alt+Left / Alt+Right shortcuts.
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);
        QTest::keyClick(window, Qt::Key_Left, Qt::AltModifier);
        QTRY_COMPARE_WITH_TIMEOUT(controller.position(), 4, 3000);
        QVERIFY(controller.canJumpForward());
        QTest::keyClick(window, Qt::Key_Right, Qt::AltModifier);
        QTRY_COMPARE_WITH_TIMEOUT(controller.position(), 0, 3000);
        QVERIFY(!controller.canJumpForward());

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void notesFilterChipsFilterHighlightsAndBookmarks() {
        qmlWarnings.clear();
        FakeService service;
        service.annotationsList = QJsonArray{
            QJsonObject{{QStringLiteral("id"), QStringLiteral("a1")}, {QStringLiteral("page"), 1},
                        {QStringLiteral("fragment_idx"), 0}, {QStringLiteral("quote"), QStringLiteral("Cita 1")},
                        {QStringLiteral("note"), QStringLiteral("Nota 1")}, {QStringLiteral("color"), QStringLiteral("yellow")},
                        {QStringLiteral("source"), QStringLiteral("user")}},
            QJsonObject{{QStringLiteral("id"), QStringLiteral("a2")}, {QStringLiteral("page"), 2},
                        {QStringLiteral("fragment_idx"), 1}, {QStringLiteral("quote"), QStringLiteral("Cita 2")},
                        {QStringLiteral("note"), QStringLiteral("")}, {QStringLiteral("color"), QStringLiteral("green")},
                        {QStringLiteral("source"), QStringLiteral("user")}},
            QJsonObject{{QStringLiteral("id"), QStringLiteral("b1")}, {QStringLiteral("page"), 2},
                        {QStringLiteral("fragment_idx"), 2}, {QStringLiteral("quote"), QStringLiteral("Marcador p2")},
                        {QStringLiteral("note"), QStringLiteral("Marcador")}, {QStringLiteral("color"), QStringLiteral("cyan")},
                        {QStringLiteral("source"), QStringLiteral("bookmark")}},
        };
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 3, 3000);
        window->setProperty("studyOpen", true);
        window->setProperty("studyTab", 0);

        auto *drawer = item(window->contentItem(), QStringLiteral("studyDrawer"));
        QVERIFY(drawer);
        QTRY_VERIFY_WITH_TIMEOUT(drawer->isVisible(), 3000);
        auto *notesList = item(drawer, QStringLiteral("notesList"));
        auto *chipAll = item(drawer, QStringLiteral("notesFilterAll"));
        auto *chipHighlights = item(drawer, QStringLiteral("notesFilterHighlights"));
        auto *chipBookmarks = item(drawer, QStringLiteral("notesFilterBookmarks"));
        QVERIFY(notesList && chipAll && chipHighlights && chipBookmarks);

        QTRY_COMPARE_WITH_TIMEOUT(notesList->property("count").toInt(), 3, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(chipAll->property("text").toString().contains(QStringLiteral("(3)")), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(chipHighlights->property("text").toString().contains(QStringLiteral("(2)")), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(chipBookmarks->property("text").toString().contains(QStringLiteral("(1)")), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(chipBookmarks->width() > 0 && chipBookmarks->height() > 0, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(chipBookmarks->x() > chipHighlights->x() && chipHighlights->x() > chipAll->x(), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(chipBookmarks->mapToScene(QPointF(0, 0)).x() > 0 && drawer->x() > 0, 3000);
        const QPointF bookmarksPt = chipBookmarks->mapToScene(QPointF(chipBookmarks->width() * 0.5, chipBookmarks->height() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, bookmarksPt.toPoint());
        QTRY_COMPARE_WITH_TIMEOUT(window->property("notesFilter").toString(), QStringLiteral("bookmarks"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(notesList->property("count").toInt(), 1, 3000);

        const QPointF highlightsPt = chipHighlights->mapToScene(QPointF(chipHighlights->width() * 0.5, chipHighlights->height() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, highlightsPt.toPoint());
        QTRY_COMPARE_WITH_TIMEOUT(window->property("notesFilter").toString(), QStringLiteral("highlights"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(notesList->property("count").toInt(), 2, 3000);

        const QPointF allPt = chipAll->mapToScene(QPointF(chipAll->width() * 0.5, chipAll->height() * 0.5));
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier, allPt.toPoint());
        QTRY_COMPARE_WITH_TIMEOUT(window->property("notesFilter").toString(), QStringLiteral("all"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(notesList->property("count").toInt(), 3, 3000);

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void backupDownloadAndRestoreWorkInControllerAndSettingsUi() {
        qmlWarnings.clear();
        FakeService service;
        service.backupZipPayload = QByteArray("PK\x03\x04SYNTHETIC_BACKUP_DATA_123");
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        const int booksBefore = service.booksRequests;

        const QString destZip = dir.path() + QStringLiteral("/nested/out-backup.zip");
        controller.downloadBackup(destZip, true);
        QTRY_COMPARE_WITH_TIMEOUT(service.backupGetRequests, 1, 3000);
        QCOMPARE(service.lastBackupPath, QByteArray("/api/backup?include_books=1"));
        QTRY_VERIFY_WITH_TIMEOUT(!controller.backupBusy(), 3000);
        QVERIFY(!controller.backupError());
        QVERIFY(controller.backupStatus().contains(QStringLiteral("out-backup.zip")));
        QFile saved(destZip);
        QVERIFY(saved.open(QIODevice::ReadOnly));
        QCOMPARE(saved.readAll(), service.backupZipPayload);
        saved.close();

        // Restore via settingsDialog UI controls (no blocking modal file picker).
        auto *settingsDialog = window->findChild<QObject *>(QStringLiteral("settingsDialog"));
        QVERIFY(settingsDialog);
        QMetaObject::invokeMethod(settingsDialog, "open");
        QTRY_VERIFY_WITH_TIMEOUT(settingsDialog->property("opened").toBool(), 3000);
        auto *settingsContent = settingsDialog->property("contentItem").value<QQuickItem *>();
        QVERIFY(settingsContent);
        auto *pathInput = item(settingsContent, QStringLiteral("backupPathInput"));
        auto *includeBooks = item(settingsContent, QStringLiteral("backupIncludeBooks"));
        auto *downloadBtn = item(settingsContent, QStringLiteral("downloadBackupBtn"));
        auto *restoreBtn = item(settingsContent, QStringLiteral("restoreBackupBtn"));
        auto *statusLabel = item(settingsContent, QStringLiteral("backupStatusLabel"));
        QVERIFY(pathInput && includeBooks && downloadBtn && restoreBtn && statusLabel);

        const QString secondZip = dir.path() + QStringLiteral("/ui-backup.zip");
        pathInput->setProperty("text", secondZip);
        includeBooks->setProperty("checked", false);
        QMetaObject::invokeMethod(downloadBtn, "click");
        QTRY_COMPARE_WITH_TIMEOUT(service.backupGetRequests, 2, 3000);
        QCOMPARE(service.lastBackupPath, QByteArray("/api/backup?include_books=0"));
        QTRY_VERIFY_WITH_TIMEOUT(QFileInfo::exists(secondZip), 3000);

        // Seed pageImageCache so we can verify restore clears cached pages and reloads the book.
        QImage cachedImg(2, 2, QImage::Format_ARGB32);
        cachedImg.fill(Qt::red);
        controller.pageImageCache()->insert(QStringLiteral("demo/page/1"), cachedImg);
        QCOMPARE(controller.pageImageCache()->count(), 1);
        const int bookDetailBefore = service.bookDetailRequests;

        // Clicking restoreBackupBtn opens restoreConfirmDialog without sending POST yet.
        auto *confirmDialog = window->findChild<QObject *>(QStringLiteral("restoreConfirmDialog"));
        QVERIFY(confirmDialog);
        QCOMPARE(confirmDialog->property("opened").toBool(), false);
        QMetaObject::invokeMethod(restoreBtn, "click");
        QTRY_VERIFY_WITH_TIMEOUT(confirmDialog->property("opened").toBool(), 3000);
        QTest::qWait(50);
        QCOMPARE(service.restorePostRequests, 0);

        // Cancelling closes the dialog and sends no POST.
        auto *confirmFooter = confirmDialog->property("footer").value<QQuickItem *>();
        QVERIFY(confirmFooter);
        auto *cancelBtn = item(confirmFooter, QStringLiteral("restoreCancelBtn"));
        auto *confirmBtn = item(confirmFooter, QStringLiteral("restoreConfirmBtn"));
        QVERIFY(cancelBtn && confirmBtn);
        QMetaObject::invokeMethod(cancelBtn, "click");
        QTRY_VERIFY_WITH_TIMEOUT(!confirmDialog->property("opened").toBool(), 3000);
        QTest::qWait(50);
        QCOMPARE(service.restorePostRequests, 0);

        // Confirming sends POST, clears pageImageCache, and reloads the current book.
        QMetaObject::invokeMethod(restoreBtn, "click");
        QTRY_VERIFY_WITH_TIMEOUT(confirmDialog->property("opened").toBool(), 3000);
        QMetaObject::invokeMethod(confirmBtn, "click");
        QTRY_VERIFY_WITH_TIMEOUT(!confirmDialog->property("opened").toBool(), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.restorePostRequests, 1, 3000);
        QCOMPARE(service.lastRestoreContentType, QByteArray("application/zip"));
        QCOMPARE(service.lastRestoreBody, service.backupZipPayload);
        QTRY_VERIFY_WITH_TIMEOUT(!controller.backupBusy(), 3000);
        QVERIFY(!controller.backupError());
        QVERIFY(statusLabel->property("text").toString().contains(QStringLiteral("restaurado")));
        QTRY_VERIFY_WITH_TIMEOUT(service.booksRequests > booksBefore, 3000);
        QCOMPARE(controller.pageImageCache()->count(), 0);
        QTRY_VERIFY_WITH_TIMEOUT(service.bookDetailRequests > bookDetailBefore, 3000);
        QCOMPARE(controller.bookId(), QStringLiteral("demo"));
        QCOMPARE(controller.size(), 3);

        // Re-entrancy guard ignores overlapping restoreBackup and downloadBackup while busy.
        service.restoreDelayMs = 200;
        const int getBeforeBusy = service.backupGetRequests;
        const int postBeforeBusy = service.restorePostRequests;
        controller.restoreBackup(secondZip);
        QVERIFY(controller.backupBusy());
        controller.restoreBackup(secondZip);
        controller.downloadBackup(destZip, false);
        QTRY_VERIFY_WITH_TIMEOUT(!controller.backupBusy(), 3000);
        QCOMPARE(service.restorePostRequests, postBeforeBusy + 1);
        QCOMPARE(service.backupGetRequests, getBeforeBusy);
        service.restoreDelayMs = 0;

        // Missing book after restore falls back cleanly without stopping the server.
        service.hideDemoBook = true;
        const int detailBeforeMissing = service.bookDetailRequests;
        controller.restoreBackup(secondZip);
        QTRY_VERIFY_WITH_TIMEOUT(!controller.backupBusy(), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(service.bookDetailRequests > detailBeforeMissing, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(controller.bookId().isEmpty(), 3000);
        QCOMPARE(controller.ready(), true);
        QVERIFY(controller.mode() != QStringLiteral("error"));
        QCOMPARE(controller.size(), 0);
        QVERIFY(!controller.backupError());
        service.hideDemoBook = false;

        // Directory path is rejected cleanly without sending a POST.
        const int postBeforeDir = service.restorePostRequests;
        controller.restoreBackup(dir.path());
        QVERIFY(!controller.backupBusy());
        QVERIFY(controller.backupError());
        QVERIFY(controller.backupStatus().contains(QStringLiteral("archivo válido")));
        QTest::qWait(50);
        QCOMPARE(service.restorePostRequests, postBeforeDir);

        // Server error during restore surfaces backupError cleanly.
        service.rejectRestore = true;
        const int postBeforeError = service.restorePostRequests;
        controller.restoreBackup(secondZip);
        QTRY_COMPARE_WITH_TIMEOUT(service.restorePostRequests, postBeforeError + 1, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(!controller.backupBusy(), 3000);
        QVERIFY(controller.backupError());
        QVERIFY(controller.backupStatus().contains(QStringLiteral("zip invalido")));

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void supersededHighlightReplyDoesNotOverwriteCurrent() {
        FakeService service;
        QVERIFY(service.listen());
        auto pdf = demoBook();
        pdf[QStringLiteral("kind")] = QStringLiteral("pdf");
        service.book = QJsonDocument(pdf).toJson(QJsonDocument::Compact);
        service.includeOtherBook = true;
        service.locateDelaysMs.insert(1, 200);
        service.locatePayloads.insert(
            1, R"({"locatable":true,"x":111,"y":10,"width":100,"height":40,"imageWidth":1160,"imageHeight":1500})");
        service.locatePayloads.insert(
            2, R"({"locatable":true,"x":222,"y":10,"width":100,"height":40,"imageWidth":1160,"imageHeight":1500})");

        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setReadinessTimeout(2000);
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(service.locatedPositions.contains(0), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(controller.highlight().contains(QStringLiteral("\"x\":10")), 3000);

        QStringList seenHighlights;
        QObject::connect(&controller, &Controller::highlightChanged, &controller, [&] {
            seenHighlights.append(controller.highlight());
        });

        // Request slow highlight for position 1, then immediately supersede with position 2.
        controller.seek(1);
        QTRY_VERIFY_WITH_TIMEOUT(service.locatedPositions.contains(1), 3000);
        controller.seek(2);
        QTRY_VERIFY_WITH_TIMEOUT(controller.highlight().contains(QStringLiteral("\"x\":222")), 3000);

        // Wait past reply 1's delay and verify the superseded highlight never overwrote position 2.
        QTest::qWait(280);
        QCOMPARE(controller.highlight(), QString::fromUtf8(service.locatePayloads.value(2)));
        for (const QString &h : seenHighlights)
            QVERIFY(!h.contains(QStringLiteral("\"x\":111")));

        // Switching books while a slow highlight is in flight must not leak the old book's highlight.
        service.locatedPositions.clear();
        seenHighlights.clear();
        controller.seek(1);
        QTRY_VERIFY_WITH_TIMEOUT(service.locatedPositions.contains(1), 3000);
        controller.openBook(QStringLiteral("other"));
        QTRY_COMPARE_WITH_TIMEOUT(controller.bookId(), QStringLiteral("other"), 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.mode(), QStringLiteral("paused"), 3000);
        QTest::qWait(280);
        QCOMPARE(controller.highlight(), QStringLiteral("{\"locatable\":false}"));
        for (const QString &h : seenHighlights)
            QVERIFY(!h.contains(QStringLiteral("\"x\":111")));

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void fullPageEpubRendersMultipleParagraphsWithExactHighlight() {
        qmlWarnings.clear();
        FakeService service;
        QJsonObject epub{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Hijacking Bitcoin")},
            {QStringLiteral("kind"), QStringLiteral("epub")},
            {QStringLiteral("pages"), 2},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Capítulo Uno")}},
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Frase repetida.")}},
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Frase repetida.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Segunda página.")}},
            }}
        };
        service.book = QJsonDocument(epub).toJson(QJsonDocument::Compact);
        service.pageBlocksMap.insert(1, QJsonArray{
            QJsonObject{{QStringLiteral("type"), QStringLiteral("heading")}, {QStringLiteral("level"), 1},
                        {QStringLiteral("text"), QStringLiteral("Capítulo Uno")}, {QStringLiteral("fragment_idx"), 0}},
            QJsonObject{{QStringLiteral("type"), QStringLiteral("p")},
                        {QStringLiteral("text"), QStringLiteral("Frase repetida.")}, {QStringLiteral("fragment_idx"), 1}},
            QJsonObject{{QStringLiteral("type"), QStringLiteral("p")},
                        {QStringLiteral("text"), QStringLiteral("Frase repetida.")}, {QStringLiteral("fragment_idx"), 2}},
        });
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 4, 3000);
        // Full page shows ALL paragraphs on page 1, not just one sentence!
        QTRY_VERIFY_WITH_TIMEOUT(controller.pageText().contains(QStringLiteral("Capítulo Uno")), 3000);
        QVERIFY(controller.pageText().contains(QStringLiteral("Frase repetida.")));
        QVERIFY(!controller.pageText().contains(QStringLiteral("Segunda página.")));
        QCOMPARE(controller.pageBlocks().size(), 3);

        // First duplicate highlights at earlier offset than second duplicate.
        controller.seek(1);
        const int firstStart = controller.activeFragmentStart();
        const int firstEnd = controller.activeFragmentEnd();
        QVERIFY(firstStart >= 0 && firstEnd > firstStart);
        QCOMPARE(controller.pageText().mid(firstStart, firstEnd - firstStart), QStringLiteral("Frase repetida."));

        controller.seek(2);
        const int secondStart = controller.activeFragmentStart();
        const int secondEnd = controller.activeFragmentEnd();
        QVERIFY(secondStart > firstEnd);
        QCOMPARE(controller.pageText().mid(secondStart, secondEnd - secondStart), QStringLiteral("Frase repetida."));

        const QString rich = controller.pageRichText(QStringLiteral("#ffffff"), QStringLiteral("#224466"));
        QVERIFY(rich.contains(QStringLiteral("<h2")));
        QCOMPARE(rich.count(QStringLiteral("background-color:#224466;")), 1);

        QQuickItem *fragment = item(window->contentItem(), QStringLiteral("fragment"));
        QVERIFY(fragment);
        QVERIFY(fragment->property("text").toString().contains(QStringLiteral("Capítulo Uno")));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void addAnnotationQuotePostsExactSelectedSubstring() {
        FakeService service;
        QJsonObject pdf = demoBook();
        pdf.insert(QStringLiteral("kind"), QStringLiteral("pdf"));
        service.book = QJsonDocument(pdf).toJson(QJsonDocument::Compact);
        service.pageWordsMap.insert(1, QJsonObject{
            {QStringLiteral("width"), 600.0},
            {QStringLiteral("height"), 800.0},
            {QStringLiteral("words"), QJsonArray{
                QJsonObject{{QStringLiteral("xMin"), 50.0}, {QStringLiteral("yMin"), 100.0},
                            {QStringLiteral("xMax"), 120.0}, {QStringLiteral("yMax"), 120.0},
                            {QStringLiteral("text"), QStringLiteral("Primera")}},
                QJsonObject{{QStringLiteral("xMin"), 128.0}, {QStringLiteral("yMin"), 100.0},
                            {QStringLiteral("xMax"), 180.0}, {QStringLiteral("yMax"), 120.0},
                            {QStringLiteral("text"), QStringLiteral("frase")}},
            }}
        });
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        // PDF word boxes fetched automatically for page 1.
        QTRY_VERIFY_WITH_TIMEOUT(controller.pageWords().value(QStringLiteral("words")).toList().size() == 2, 3000);

        const QString rectJson = QStringLiteral("{\"locatable\":true,\"x\":10,\"y\":20,\"width\":100,\"height\":24,\"imageWidth\":1200,\"imageHeight\":1600}");
        controller.addAnnotationQuote(QStringLiteral("frase de"), QStringLiteral("nota precisa"), QStringLiteral("pink"), 1, rectJson);
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsPosts, 1, 3000);
        const QJsonObject posted = QJsonDocument::fromJson(service.lastAnnotationPostBody).object();
        QCOMPARE(posted.value(QStringLiteral("quote")).toString(), QStringLiteral("frase de"));
        QCOMPARE(posted.value(QStringLiteral("note")).toString(), QStringLiteral("nota precisa"));
        QCOMPARE(posted.value(QStringLiteral("color")).toString(), QStringLiteral("pink"));
        QCOMPARE(posted.value(QStringLiteral("page")).toInt(), 1);
        QCOMPARE(posted.value(QStringLiteral("rect_json")).toString(), rectJson);
        controller.stop();
    }

    void tableReadAloudSummarizesAndFallsBackGracefully() {
        FakeService service;
        QJsonObject tableBook{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Libro con tabla")},
            {QStringLiteral("kind"), QStringLiteral("epub")},
            {QStringLiteral("pages"), 2},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Introducción.")}},
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("| Col A | Col B |\n| 1 | 2 |")},
                            {QStringLiteral("block_type"), QStringLiteral("table")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Conclusión.")}},
            }}
        };
        service.book = QJsonDocument(tableBook).toJson(QJsonDocument::Compact);
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);

        // Play fragment 0, advance to table fragment 1.
        controller.play();
        QTRY_COMPARE_WITH_TIMEOUT(service.spokenTexts.size(), 1, 3000);
        QCOMPARE(service.spokenTexts.at(0), QStringLiteral("Introducción."));
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);

        controller.audioFinished();
        QCOMPARE(controller.position(), 1);
        QCOMPARE(controller.blockType(), QStringLiteral("table"));
        QTRY_COMPARE_WITH_TIMEOUT(service.tableSummaryRequests, 1, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.spokenTexts.size(), 2, 3000);
        QCOMPARE(service.spokenTexts.at(1), QStringLiteral("El agente le resumirá la tabla."));
        QTRY_COMPARE_WITH_TIMEOUT(controller.tableSummaryText(), QStringLiteral("Resumen breve de la tabla."), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);

        // Intro finished -> speaks the returned summary.
        controller.audioFinished();
        QTRY_COMPARE_WITH_TIMEOUT(service.spokenTexts.size(), 3, 3000);
        QCOMPARE(service.spokenTexts.at(2), QStringLiteral("Resumen breve de la tabla."));
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);

        // Summary finished -> resumes next fragment!
        controller.audioFinished();
        QCOMPARE(controller.position(), 2);
        QTRY_COMPARE_WITH_TIMEOUT(service.spokenTexts.size(), 4, 3000);
        QCOMPARE(service.spokenTexts.at(3), QStringLiteral("Conclusión."));

        // Error fallback: when /table-summary returns 500, falls back to speaking raw table text.
        service.rejectTableSummary = true;
        service.spokenTexts.clear();
        controller.seek(1);
        QTRY_COMPARE_WITH_TIMEOUT(service.tableSummaryRequests, 2, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(service.spokenTexts.size(), 1, 3000);
        QCOMPARE(service.spokenTexts.at(0), QStringLiteral("El agente le resumirá la tabla."));
        QTRY_VERIFY_WITH_TIMEOUT(controller.tableSummaryText().isEmpty(), 3000);
        QTRY_VERIFY_WITH_TIMEOUT(!controller.audioSource().isEmpty(), 3000);
        controller.audioFinished();
        QTRY_COMPARE_WITH_TIMEOUT(service.spokenTexts.size(), 2, 3000);
        QCOMPARE(service.spokenTexts.at(1), QStringLiteral("| Col A | Col B |\n| 1 | 2 |"));

        controller.stop();
    }

    void openSourceProvidersAcceptedAndOrderedInSettings() {
        qmlWarnings.clear();
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.setProvider(QStringLiteral("gemini"));
        QCOMPARE(controller.provider(), QStringLiteral("gemini"));
        controller.setProvider(QStringLiteral("openai_compat"));
        QCOMPARE(controller.provider(), QStringLiteral("openai_compat"));
        controller.setProvider(QStringLiteral("local_cli"));
        QCOMPARE(controller.provider(), QStringLiteral("local_cli"));

        auto *settingsDialog = window->findChild<QObject *>(QStringLiteral("settingsDialog"));
        QVERIFY(settingsDialog);
        QMetaObject::invokeMethod(settingsDialog, "open");
        QTRY_VERIFY_WITH_TIMEOUT(settingsDialog->property("opened").toBool(), 3000);
        auto *settingsContent = settingsDialog->property("contentItem").value<QQuickItem *>();
        QVERIFY(settingsContent);
        auto *providerCombo = item(settingsContent, QStringLiteral("provider"));
        QVERIFY(providerCombo);
        const QVariantList model = providerCombo->property("model").toList();
        QStringList values;
        for (const QVariant &v : model)
            values.append(v.toMap().value(QStringLiteral("value")).toString());
        QVERIFY(values.contains(QStringLiteral("mock")));
        QVERIFY(values.contains(QStringLiteral("ollama")));
        QVERIFY(values.contains(QStringLiteral("gemini")));
        QVERIFY(values.contains(QStringLiteral("openai_compat")));
        QVERIFY(values.contains(QStringLiteral("local_cli")));
        QVERIFY(values.contains(QStringLiteral("api")));
        QVERIFY(values.contains(QStringLiteral("chatgpt")));
        QVERIFY(values.indexOf(QStringLiteral("ollama")) < values.indexOf(QStringLiteral("chatgpt")));
        QVERIFY(values.indexOf(QStringLiteral("gemini")) < values.indexOf(QStringLiteral("chatgpt")));
        QVERIFY(values.indexOf(QStringLiteral("openai_compat")) < values.indexOf(QStringLiteral("chatgpt")));
        QVERIFY(values.indexOf(QStringLiteral("local_cli")) < values.indexOf(QStringLiteral("chatgpt")));
        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void ensurePageWordsAndSpreadModeFetchBothPages() {
        FakeService service;
        QJsonObject pdf{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Spread PDF")},
            {QStringLiteral("kind"), QStringLiteral("pdf")},
            {QStringLiteral("pages"), 4},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Portada.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Izquierda.")}},
                QJsonObject{{QStringLiteral("page"), 3}, {QStringLiteral("text"), QStringLiteral("Derecha.")}},
                QJsonObject{{QStringLiteral("page"), 4}, {QStringLiteral("text"), QStringLiteral("Final.")}},
            }}
        };
        service.book = QJsonDocument(pdf).toJson(QJsonDocument::Compact);
        auto makeWords = [](const QString &word) {
            return QJsonObject{
                {QStringLiteral("width"), 600.0},
                {QStringLiteral("height"), 800.0},
                {QStringLiteral("words"), QJsonArray{
                    QJsonObject{{QStringLiteral("xMin"), 10.0}, {QStringLiteral("yMin"), 20.0},
                                {QStringLiteral("xMax"), 80.0}, {QStringLiteral("yMax"), 40.0},
                                {QStringLiteral("text"), word}},
                }}
            };
        };
        service.pageWordsMap.insert(1, makeWords(QStringLiteral("Uno")));
        service.pageWordsMap.insert(2, makeWords(QStringLiteral("Dos")));
        service.pageWordsMap.insert(3, makeWords(QStringLiteral("Tres")));
        service.pageWordsMap.insert(4, makeWords(QStringLiteral("Cuatro")));
        QVERIFY(service.listen());

        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 4, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(controller.pageWordsFor(1).value(QStringLiteral("words")).toList().size() == 1, 3000);

        controller.setSpreadMode(true);
        controller.goToPage(2);
        QTRY_VERIFY_WITH_TIMEOUT(controller.pageWordsFor(2).value(QStringLiteral("words")).toList().size() == 1, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(controller.pageWordsFor(3).value(QStringLiteral("words")).toList().size() == 1, 3000);

        // On-demand fetch works even for a non-current page.
        QVERIFY(controller.pageWordsFor(4).isEmpty());
        controller.ensurePageWords(4);
        QTRY_VERIFY_WITH_TIMEOUT(controller.pageWordsFor(4).value(QStringLiteral("words")).toList().size() == 1, 3000);

        controller.setSpreadMode(false);
        controller.stop();
    }

    void pageRichTextRendersSavedAnnotationsAndNoteBadge() {
        FakeService service;
        QJsonObject epub{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Anotaciones")},
            {QStringLiteral("kind"), QStringLiteral("epub")},
            {QStringLiteral("pages"), 2},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Primer bloque activo.")}},
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Una frase importante y <segura> en el libro.")}},
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Fin del párrafo tres.")}},
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Inicio del párrafo cuatro.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Otra página.")}},
            }}
        };
        service.book = QJsonDocument(epub).toJson(QJsonDocument::Compact);
        service.annotationsList = QJsonArray{
            QJsonObject{
                {QStringLiteral("id"), QStringLiteral("ann\"1")},
                {QStringLiteral("page"), 1},
                {QStringLiteral("quote"), QStringLiteral("FRASE   importante")},
                {QStringLiteral("note"), QStringLiteral("Revisar luego")},
                {QStringLiteral("color"), QStringLiteral("cyan")},
            },
            QJsonObject{
                {QStringLiteral("id"), QStringLiteral("annPlain")},
                {QStringLiteral("page"), 1},
                {QStringLiteral("quote"), QStringLiteral("en el libro.")},
                {QStringLiteral("note"), QStringLiteral("")},
                {QStringLiteral("color"), QStringLiteral("cyan")},
            },
            QJsonObject{
                {QStringLiteral("id"), QStringLiteral("annCross")},
                {QStringLiteral("page"), 1},
                {QStringLiteral("quote"), QStringLiteral("párrafo tres.\nInicio del")},
                {QStringLiteral("note"), QStringLiteral("")},
                {QStringLiteral("color"), QStringLiteral("green")},
            },
            QJsonObject{
                {QStringLiteral("id"), QStringLiteral("ann2")},
                {QStringLiteral("page"), 2},
                {QStringLiteral("quote"), QStringLiteral("Otra página.")},
                {QStringLiteral("note"), QStringLiteral("No debe salir en página 1")},
                {QStringLiteral("color"), QStringLiteral("pink")},
            }
        };
        QVERIFY(service.listen());

        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 5, 3000);
        QTRY_COMPARE_WITH_TIMEOUT(controller.annotations().size(), 4, 3000);
        QTRY_VERIFY_WITH_TIMEOUT(controller.pageText().contains(QStringLiteral("frase importante")), 3000);

        // No literal [nota] injection; note highlight is darker + underlined, plain is lighter + none.
        const QString richInactive = controller.pageRichText(QStringLiteral("#eaeaea"), QStringLiteral("#224466"));
        QVERIFY(!richInactive.contains(QStringLiteral("[nota]")));
        QVERIFY(richInactive.contains(QStringLiteral("href=\"ann:ann&quot;1\"")));
        QVERIFY(richInactive.contains(QStringLiteral("href=\"ann:ann&quot;1\" style=\"text-decoration:underline;color:#eaeaea;background-color:#155866;\"")));
        QVERIFY(richInactive.contains(QStringLiteral("href=\"ann:annPlain\" style=\"text-decoration:none;color:#eaeaea;background-color:#1c404a;\"")));
        QVERIFY(richInactive.contains(QStringLiteral("&lt;segura&gt;")));
        QVERIFY(richInactive.contains(QStringLiteral("background-color:#224466;")));
        QVERIFY(!richInactive.contains(QStringLiteral("ann:ann2")));

        // Cross-block multi-paragraph quote highlights across both overlapping blocks.
        QCOMPARE(richInactive.count(QStringLiteral("href=\"ann:annCross\"")), 2);
        QVERIFY(richInactive.contains(QStringLiteral("href=\"ann:annCross\" style=\"text-decoration:none;color:#eaeaea;background-color:#224229;\">párrafo tres.</a>")));
        QVERIFY(richInactive.contains(QStringLiteral("href=\"ann:annCross\" style=\"text-decoration:none;color:#eaeaea;background-color:#224229;\">Inicio del</a>")));

        // Active block prioritizes narration highlight (#224466) over annotation color.
        controller.seek(1);
        const QString richActive = controller.pageRichText(QStringLiteral("#eaeaea"), QStringLiteral("#224466"));
        QVERIFY(richActive.contains(QStringLiteral("href=\"ann:ann&quot;1\"")));
        QVERIFY(!richActive.contains(QStringLiteral("background-color:#155866;")));
        QVERIFY(!richActive.contains(QStringLiteral("background-color:#1c404a;")));
        QVERIFY(richActive.contains(QStringLiteral("background-color:#224466;")));
        controller.stop();
    }

    void cloudPrefetchErrorSuppressedWhenNotReading() {
        FakeService service;
        QJsonObject epub{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Cloud")},
            {QStringLiteral("kind"), QStringLiteral("epub")},
            {QStringLiteral("pages"), 1},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Hola mundo.")}},
            }}
        };
        service.book = QJsonDocument(epub).toJson(QJsonDocument::Compact);
        service.rejectNarration = true;
        QVERIFY(service.listen());

        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        controller.setVoiceMode(QStringLiteral("cloud"));
        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 1, 3000);

        // Passive startup/paused mode: no error toast should appear.
        QTest::qWait(250);
        QVERIFY(controller.error().isEmpty());

        controller.setVoiceMode(QStringLiteral("local"));
        controller.stop();
    }

    void vimModeCommandBarEdgeTurnAndVisualColors() {
        qmlWarnings.clear();
        FakeService service;
        QJsonObject epub{
            {QStringLiteral("id"), QStringLiteral("demo")},
            {QStringLiteral("title"), QStringLiteral("Vim Reader")},
            {QStringLiteral("kind"), QStringLiteral("epub")},
            {QStringLiteral("pages"), 3},
            {QStringLiteral("position"), 0},
            {QStringLiteral("parts"), QJsonArray{
                QJsonObject{{QStringLiteral("page"), 1}, {QStringLiteral("text"), QStringLiteral("Primera página de prueba.")}},
                QJsonObject{{QStringLiteral("page"), 2}, {QStringLiteral("text"), QStringLiteral("Segunda página de prueba.")}},
                QJsonObject{{QStringLiteral("page"), 3}, {QStringLiteral("text"), QStringLiteral("Tercera página de prueba.")}},
            }}
        };
        service.book = QJsonDocument(epub).toJson(QJsonDocument::Compact);
        QVERIFY(service.listen());

        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(dir.path());
        QQmlApplicationEngine engine;
        engine.rootContext()->setContextProperty("theme", &theme);
        engine.rootContext()->setContextProperty("backend", &controller);
        engine.load(QUrl("qrc:/Main.qml"));
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());
        QVERIFY(window);

        controller.start();
        QTRY_COMPARE_WITH_TIMEOUT(controller.size(), 3, 3000);
        QCOMPARE(controller.page(), 1);

        auto *modeLabel = item(window->contentItem(), QStringLiteral("vimModeLabelText"));
        QVERIFY(modeLabel);
        QCOMPARE(modeLabel->property("text").toString(), QStringLiteral("NORMAL"));

        auto *cmdBar = item(window->contentItem(), QStringLiteral("vimCommandBar"));
        auto *cmdInput = item(window->contentItem(), QStringLiteral("vimCommandInput"));
        auto *readerView = item(window->contentItem(), QStringLiteral("readerView"));
        QVERIFY(cmdBar);
        QVERIFY(cmdInput);
        QVERIFY(readerView);
        QCOMPARE(cmdBar->isVisible(), false);

        // ':' opens vimCommandBar and switches indicator to :COMANDO.
        QTest::keyClick(window, Qt::Key_Colon);
        QCOMPARE(window->property("vimCommandOpen").toBool(), true);
        QCOMPARE(cmdBar->isVisible(), true);
        QCOMPARE(modeLabel->property("text").toString(), QStringLiteral(":COMANDO"));

        // ':2' jumps to page 2 and closes bar.
        cmdInput->setProperty("text", QStringLiteral("2"));
        QTest::keyClick(window, Qt::Key_Return);
        QCOMPARE(window->property("vimCommandOpen").toBool(), false);
        QCOMPARE(cmdBar->isVisible(), false);
        QTRY_COMPARE_WITH_TIMEOUT(controller.page(), 2, 3000);
        QCOMPARE(modeLabel->property("text").toString(), QStringLiteral("NORMAL"));

        // ':' + 'w' triggers sync and closes bar.
        QTest::keyClick(window, Qt::Key_Colon);
        QCOMPARE(window->property("vimCommandOpen").toBool(), true);
        cmdInput->setProperty("text", QStringLiteral("w"));
        QTest::keyClick(window, Qt::Key_Return);
        QCOMPARE(window->property("vimCommandOpen").toBool(), false);
        QCOMPARE(cmdBar->isVisible(), false);

        // ':' + Escape closes bar and returns focus to readerView.
        QTest::keyClick(window, Qt::Key_Colon);
        QCOMPARE(window->property("vimCommandOpen").toBool(), true);
        QTest::keyClick(window, Qt::Key_Escape);
        QCOMPARE(window->property("vimCommandOpen").toBool(), false);
        QCOMPARE(cmdBar->isVisible(), false);
        QVERIFY(readerView->property("activeFocus").toBool());

        // Edge auto-page-turn with anti-bounce cooldown.
        readerView->setProperty("contentY", 0);
        QMetaObject::invokeMethod(readerView, "scrollWithPageTurn", Q_ARG(QVariant, 500));
        QTRY_COMPARE_WITH_TIMEOUT(controller.page(), 3, 3000);

        // Immediately calling scrollWithPageTurn again is ignored by cooldown.
        QMetaObject::invokeMethod(readerView, "scrollWithPageTurn", Q_ARG(QVariant, -500));
        QCOMPARE(controller.page(), 3);

        // After cooldown expires, scrolling up at top turns back with pendingScrollToBottom.
        QTest::qWait(320);
        readerView->setProperty("contentY", 0);
        QMetaObject::invokeMethod(readerView, "scrollWithPageTurn", Q_ARG(QVariant, -500));
        QTRY_COMPARE_WITH_TIMEOUT(controller.page(), 2, 3000);

        // Visual mode indicator and color shortcuts (1-5).
        QTest::keyClick(window, Qt::Key_V);
        QCOMPARE(window->property("visualMode").toBool(), true);
        QCOMPARE(modeLabel->property("text").toString(), QStringLiteral("VISUAL"));
        QTest::keyClick(window, Qt::Key_2);
        QCOMPARE(window->property("visualMode").toBool(), false);
        QCOMPARE(modeLabel->property("text").toString(), QStringLiteral("NORMAL"));
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsPosts, 1, 3000);
        QCOMPARE(service.annotationsList.at(0).toObject().value(QStringLiteral("color")).toString(),
                 QStringLiteral("cyan"));

        QTest::keyClick(window, Qt::Key_V);
        QTest::keyClick(window, Qt::Key_5);
        QCOMPARE(window->property("visualMode").toBool(), false);
        QTRY_COMPARE_WITH_TIMEOUT(service.annotationsPosts, 2, 3000);
        QCOMPARE(service.annotationsList.at(1).toObject().value(QStringLiteral("color")).toString(),
                 QStringLiteral("orange"));

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }

    void focusModeHoverAutoReveal() {
        FakeService service;
        QVERIFY(service.listen());
        QTemporaryDir dir;
        Controller controller;
        controller.setServerCommand(startScript(dir.path(), service.url()), {}, dir.path());
        Theme theme(QStringLiteral("/nonexistent-palette"));
        QQmlApplicationEngine engine;
        QStringList qmlWarnings;
        connect(&engine, &QQmlEngine::warnings, &engine, [&qmlWarnings](const QList<QQmlError> &warnings) {
            for (const auto &warning : warnings)
                qmlWarnings.append(warning.toString());
        });
        engine.rootContext()->setContextProperty(QStringLiteral("backend"), &controller);
        engine.rootContext()->setContextProperty(QStringLiteral("theme"), &theme);
        engine.load(QUrl(QStringLiteral("qrc:/Main.qml")));
        QVERIFY(!engine.rootObjects().isEmpty());
        auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
        QVERIFY(window);
        window->show();
        QVERIFY(QTest::qWaitForWindowExposed(window));
        controller.start();
        QTRY_VERIFY_WITH_TIMEOUT(controller.ready() && controller.size() > 0, 3000);

        auto *toolbar = item(window->contentItem(), QStringLiteral("toolbar"));
        auto *scrubber = item(window->contentItem(), QStringLiteral("readingScrubber"));
        auto *questionPanel = item(window->contentItem(), QStringLiteral("questionPanel"));
        auto *studyDrawer = item(window->contentItem(), QStringLiteral("studyDrawer"));
        QVERIFY(toolbar && scrubber && questionPanel && studyDrawer);

        QCOMPARE(toolbar->isVisible(), true);
        QCOMPARE(scrubber->isVisible(), true);
        QCOMPARE(questionPanel->isVisible(), true);
        QCOMPARE(studyDrawer->isVisible(), false);

        window->setProperty("focusMode", true);
        QCOMPARE(toolbar->isVisible(), false);
        QCOMPARE(scrubber->isVisible(), false);
        QCOMPARE(questionPanel->isVisible(), false);
        QCOMPARE(studyDrawer->isVisible(), false);

        window->setProperty("focusTopPeek", true);
        QCOMPARE(toolbar->isVisible(), true);
        QCOMPARE(scrubber->isVisible(), true);
        QCOMPARE(questionPanel->isVisible(), false);
        QCOMPARE(studyDrawer->isVisible(), false);

        window->setProperty("focusTopPeek", false);
        window->setProperty("focusBottomPeek", true);
        QCOMPARE(toolbar->isVisible(), false);
        QCOMPARE(questionPanel->isVisible(), true);
        QCOMPARE(studyDrawer->isVisible(), false);

        window->setProperty("focusBottomPeek", false);
        window->setProperty("focusRightPeek", true);
        QCOMPARE(toolbar->isVisible(), false);
        QCOMPARE(questionPanel->isVisible(), false);
        QCOMPARE(studyDrawer->isVisible(), true);

        window->setProperty("focusMode", false);
        QCOMPARE(window->property("focusTopPeek").toBool(), false);
        QCOMPARE(window->property("focusBottomPeek").toBool(), false);
        QCOMPARE(window->property("focusRightPeek").toBool(), false);
        QCOMPARE(toolbar->isVisible(), true);
        QCOMPARE(questionPanel->isVisible(), true);
        QCOMPARE(studyDrawer->isVisible(), false);

        QVERIFY2(qmlWarnings.isEmpty(), qPrintable(qmlWarnings.join('\n')));
        controller.stop();
    }
};

QTEST_MAIN(NativeTests)
#include "native_tests.moc"
