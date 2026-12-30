#pragma once

#include <QObject>
#include <QPointer>
#include <QSet>
#include <QTemporaryDir>
#include <QTimer>
#include <QUrl>
#include <QVariantList>
#include <QVariantMap>
#include <QDesktopServices>
#include <QHash>
#include <memory>

#include "pageimageprovider.h"

class QNetworkAccessManager;
class QNetworkReply;
class QProcess;
class FilePicker;
class VoiceInput;

// Owns the local Lector service and narrates the sample through it.
//
// The service is a child process started the way ./lector starts it: Python
// running app.py --desktop, readiness taken from the first stdout line. Only
// the exact loopback address that line names is accepted, and POSTs carry that
// address as Origin, which is what the server validates.
//
// Every narration request belongs to a revision. A reply that arrives after a
// pause, a seek, or a newer request is discarded instead of overwriting what
// the window shows.
class Controller : public QObject {
    Q_OBJECT
    Q_PROPERTY(QString mode READ mode NOTIFY modeChanged)
    Q_PROPERTY(QString title READ title NOTIFY titleChanged)
    Q_PROPERTY(QString text READ text NOTIFY textChanged)
    Q_PROPERTY(int position READ position NOTIFY positionChanged)
    Q_PROPERTY(int size READ size NOTIFY sizeChanged)
    Q_PROPERTY(int page READ page NOTIFY pageChanged)
    Q_PROPERTY(int pages READ pages NOTIFY pagesChanged)
    Q_PROPERTY(QString error READ error NOTIFY errorChanged)
    Q_PROPERTY(bool ready READ ready NOTIFY readyChanged)
    Q_PROPERTY(bool playing READ playing NOTIFY playingChanged)
    Q_PROPERTY(QUrl audioSource READ audioSource NOTIFY audioSourceChanged)
    // Stays true once any narration has arrived, so the QML Loader that holds
    // the media player stays loaded instead of being recreated.
    Q_PROPERTY(bool hasAudio READ hasAudio NOTIFY hasAudioChanged)
    Q_PROPERTY(QVariantList library READ library NOTIFY libraryChanged)
    Q_PROPERTY(QString answer READ answer NOTIFY answerChanged)
    // Modo de lectura: texto del fragmento o página renderizada del PDF.
    Q_PROPERTY(bool textView READ textView NOTIFY textViewChanged)
    Q_PROPERTY(QString format READ format NOTIFY formatChanged)
    Q_PROPERTY(QUrl pageImageUrl READ pageImageUrl NOTIFY pageImageUrlChanged)
    Q_PROPERTY(QUrl fastPageImageUrl READ fastPageImageUrl NOTIFY pageImageUrlChanged)
    Q_PROPERTY(QString bookId READ bookId NOTIFY bookIdChanged)
    Q_PROPERTY(QString voiceMode READ voiceMode NOTIFY voiceModeChanged)
    Q_PROPERTY(QString provider READ provider NOTIFY providerChanged)
    Q_PROPERTY(QStringList models READ models NOTIFY modelsChanged)
    Q_PROPERTY(QString selectedModel READ selectedModel NOTIFY modelsChanged)
    Q_PROPERTY(QString accountStatus READ accountStatus NOTIFY accountStatusChanged)
    Q_PROPERTY(bool recording READ recording NOTIFY recordingChanged)
    Q_PROPERTY(QString transcript READ transcript NOTIFY transcriptChanged)
    // Result of "Abrí tal PDF": empty, "Abriendo…" or a clear reason for an
    // ambiguous, missing or still-empty catalog.
    Q_PROPERTY(QString commandFeedback READ commandFeedback NOTIFY commandFeedbackChanged)

    // Modo "seguir lector": mientras está activo, el pasaje actual se resalta
    // sobre la página PDF y se centra al cambiar de fragmento, incluso con zoom
    // y en modo foco.
    Q_PROPERTY(bool followReader READ followReader NOTIFY followReaderChanged)
    // Rect del pasaje actual en píxeles de la imagen renderizada (JSON), o
    // {"locatable":false} cuando el texto no se puede localizar.
    Q_PROPERTY(QString highlight READ highlight NOTIFY highlightChanged)

    // Conversación por voz opcional durante la narración. El micrófono solo se
    // abre con el modo activado y la lectura en curso.
    Q_PROPERTY(bool conversationEnabled READ conversationEnabled NOTIFY conversationChanged)
    Q_PROPERTY(bool conversationAvailable READ conversationAvailable NOTIFY conversationChanged)
    Q_PROPERTY(QString conversationState READ conversationState NOTIFY conversationChanged)
    Q_PROPERTY(QString conversationStatus READ conversationStatus NOTIFY conversationChanged)

    Q_PROPERTY(bool savingNarration READ savingNarration NOTIFY narrationSaveChanged)
    Q_PROPERTY(bool narrationSaved READ narrationSaved NOTIFY narrationSaveChanged)
    Q_PROPERTY(int narrationProgress READ narrationProgress NOTIFY narrationSaveChanged)

    Q_PROPERTY(QVariantList annotations READ annotations NOTIFY annotationsChanged)
    Q_PROPERTY(QVariantList toc READ toc NOTIFY tocChanged)
    Q_PROPERTY(QVariantList searchResults READ searchResults NOTIFY searchResultsChanged)
    Q_PROPERTY(QString searchQuery READ searchQuery NOTIFY searchQueryChanged)
    Q_PROPERTY(bool searchAllBooks READ searchAllBooks WRITE setSearchAllBooks NOTIFY searchAllBooksChanged)
    Q_PROPERTY(double playbackSpeed READ playbackSpeed NOTIFY playbackSpeedChanged)
    Q_PROPERTY(QString exportedMarkdown READ exportedMarkdown NOTIFY exportedMarkdownChanged)
    Q_PROPERTY(bool einkMode READ einkMode NOTIFY renderOptionsChanged)
    Q_PROPERTY(bool autocrop READ autocrop NOTIFY renderOptionsChanged)
    Q_PROPERTY(bool spreadMode READ spreadMode WRITE setSpreadMode NOTIFY spreadModeChanged)
    Q_PROPERTY(QString readingTheme READ readingTheme NOTIFY readingStyleChanged)
    Q_PROPERTY(int readingFontSize READ readingFontSize NOTIFY readingStyleChanged)
    Q_PROPERTY(double readingLineHeight READ readingLineHeight NOTIFY readingStyleChanged)
    Q_PROPERTY(QString readingFontFamily READ readingFontFamily NOTIFY readingStyleChanged)
    Q_PROPERTY(int readingWidthCh READ readingWidthCh NOTIFY readingStyleChanged)
    Q_PROPERTY(QString readingAlign READ readingAlign NOTIFY readingStyleChanged)
    Q_PROPERTY(bool canJumpBack READ canJumpBack NOTIFY jumpHistoryChanged)
    Q_PROPERTY(bool canJumpForward READ canJumpForward NOTIFY jumpHistoryChanged)
    Q_PROPERTY(int jumpDepth READ jumpDepth NOTIFY jumpHistoryChanged)
    Q_PROPERTY(QString backupStatus READ backupStatus NOTIFY backupChanged)
    Q_PROPERTY(bool backupBusy READ backupBusy NOTIFY backupChanged)
    Q_PROPERTY(bool backupError READ backupError NOTIFY backupChanged)
    Q_PROPERTY(QVariantList devices READ devices NOTIFY syncPanelChanged)
    Q_PROPERTY(QVariantList memoryResults READ memoryResults NOTIFY syncPanelChanged)
    Q_PROPERTY(QVariantMap readingStats READ readingStats NOTIFY syncPanelChanged)
    Q_PROPERTY(QString syncStatus READ syncStatus NOTIFY syncPanelChanged)
    Q_PROPERTY(bool asking READ asking NOTIFY askingChanged)

    // Full paginated page blocks (EPUB/text view) with exact active-fragment range.
    Q_PROPERTY(QVariantList pageBlocks READ pageBlocks NOTIFY pageBlocksChanged)
    Q_PROPERTY(QString pageText READ pageText NOTIFY pageBlocksChanged)
    Q_PROPERTY(int activeFragmentStart READ activeFragmentStart NOTIFY activeFragmentRangeChanged)
    Q_PROPERTY(int activeFragmentEnd READ activeFragmentEnd NOTIFY activeFragmentRangeChanged)
    Q_PROPERTY(int activeFragmentDocPos READ activeFragmentDocPos NOTIFY activeFragmentRangeChanged)
    Q_PROPERTY(QString blockType READ blockType NOTIFY textChanged)
    Q_PROPERTY(QString tableSummaryText READ tableSummaryText NOTIFY tableSummaryTextChanged)
    // PDF word boxes for freehand mouse selection on the rendered page.
    Q_PROPERTY(QVariantMap pageWords READ pageWords NOTIFY pageWordsChanged)

public:
    explicit Controller(QObject *parent = nullptr);
    ~Controller() override;

    bool followReader() const { return m_followReader; }
    QString highlight() const { return m_highlight; }
    Q_INVOKABLE void toggleFollowReader();

    // Defaults to the Lector project beside this build. Tests point it at a
    // script that prints a readiness line.
    void setServerCommand(const QString &program, const QStringList &arguments, const QString &directory);
    void setReadinessTimeout(int milliseconds);
    // Light periodic GET /books; tests shorten it to observe the refresh.
    void setLibraryRefreshInterval(int milliseconds);
    void setStatsHeartbeatInterval(int milliseconds);

    QString mode() const { return m_mode; }
    QString title() const { return m_title; }
    QString text() const;
    int position() const { return m_position; }
    int size() const { return m_parts.size(); }
    int page() const;
    int pages() const { return m_pages; }
    QString error() const { return m_error; }
    bool ready() const { return m_ready; }
    bool playing() const { return m_playing; }
    QUrl audioSource() const { return m_audioSource; }
    bool hasAudio() const { return m_hasAudio; }
    QVariantList library() const { return m_library; }
    QString answer() const { return m_answer; }
    bool textView() const { return m_textView; }
    QString format() const { return m_format; }
    QUrl pageImageUrl() const { return m_pageImageUrl; }
    QUrl fastPageImageUrl() const;
    QString bookId() const { return m_bookId; }
    QString voiceMode() const { return m_voiceMode; }
    QString provider() const { return m_provider; }
    QStringList models() const { return m_models; }
    QString selectedModel() const { return m_selectedModel; }
    QString accountStatus() const { return m_accountStatus; }
    bool recording() const { return m_recording; }
    QString transcript() const { return m_transcript; }
    QString commandFeedback() const { return m_commandFeedback; }
    bool conversationEnabled() const { return m_conversationEnabled; }
    bool conversationAvailable() const;
    QString conversationState() const { return m_conversationState; }
    QString conversationStatus() const { return m_conversationStatus; }

    bool savingNarration() const { return m_saveIndex >= 0; }
    bool narrationSaved() const { return m_narrationSaved; }
    int narrationProgress() const { return qMax(0, m_saveIndex); }
    QVariantList annotations() const { return m_annotations; }
    QVariantList toc() const { return m_toc; }
    QVariantList searchResults() const { return m_searchResults; }
    QString searchQuery() const { return m_searchQuery; }
    bool searchAllBooks() const { return m_searchAllBooks; }
    double playbackSpeed() const { return m_playbackSpeed; }
    QString exportedMarkdown() const { return m_exportedMarkdown; }
    Q_INVOKABLE QUrl pageImageUrlFor(int pageNum) const;
    bool einkMode() const { return m_einkMode; }
    bool autocrop() const { return m_autocrop; }
    bool spreadMode() const { return m_spreadMode; }
    Q_INVOKABLE void setSpreadMode(bool enabled);
    QString readingTheme() const { return m_readingTheme; }
    int readingFontSize() const { return m_readingFontSize; }
    double readingLineHeight() const { return m_readingLineHeight; }
    QString readingFontFamily() const { return m_readingFontFamily; }
    int readingWidthCh() const { return m_readingWidthCh; }
    QString readingAlign() const { return m_readingAlign; }
    bool canJumpBack() const { return !m_jumpStack.isEmpty(); }
    bool canJumpForward() const { return !m_jumpForwardStack.isEmpty(); }
    int jumpDepth() const { return m_jumpStack.size(); }
    QString backupStatus() const { return m_backupStatus; }
    bool backupBusy() const { return m_backupBusy; }
    bool backupError() const { return m_backupError; }
    QVariantList devices() const { return m_devices; }
    QVariantList memoryResults() const { return m_memoryResults; }
    QVariantMap readingStats() const { return m_readingStats; }
    QString syncStatus() const { return m_syncStatus; }
    bool asking() const { return m_asking; }
    QVariantList pageBlocks() const { return m_pageBlocks; }
    QString pageText() const { return m_pageText; }
    int activeFragmentStart() const { return m_activeFragmentStart; }
    int activeFragmentEnd() const { return m_activeFragmentEnd; }
    int activeFragmentDocPos() const { return m_activeFragmentDocPos; }
    QString blockType() const;
    QString tableSummaryText() const { return m_tableSummaryText; }
    QVariantMap pageWords() const;
    Q_INVOKABLE QVariantMap pageWordsFor(int pageNum) const;
    Q_INVOKABLE void ensurePageWords(int pageNum);
    Q_INVOKABLE QString pageRichText(const QString &textColor, const QString &highlightBg, const QString &mutedColor = QString()) const;
    Q_INVOKABLE void clearTableSummary();
    Q_INVOKABLE void seekBlockFragment(int fragmentIdx);
    PageImageCache *pageImageCache() { return m_pageImageCache.get(); }
    void setImageProviderRegistered(bool registered) { m_imageProviderRegistered = registered; }

    Q_INVOKABLE void clearError();
    Q_INVOKABLE void clearAnswer();
    Q_INVOKABLE void nextPage();
    Q_INVOKABLE void previousPage();

    Q_INVOKABLE void toggleEinkMode();
    Q_INVOKABLE void toggleAutocrop();
    Q_INVOKABLE void setReadingTheme(const QString &theme);
    Q_INVOKABLE void setReadingFontSize(int size);
    Q_INVOKABLE void setReadingLineHeight(double height);
    Q_INVOKABLE void setReadingFontFamily(const QString &family);
    Q_INVOKABLE void setReadingWidthCh(int widthCh);
    Q_INVOKABLE void setReadingAlign(const QString &align);
    Q_INVOKABLE bool smartJump(const QString &referenceText = QString());
    Q_INVOKABLE void jumpBack();
    Q_INVOKABLE void jumpForward();
    Q_INVOKABLE void downloadBackup(const QString &destPath, bool includeBooks = false);
    Q_INVOKABLE void restoreBackup(const QString &srcPath);
    Q_INVOKABLE void refreshSyncPanel();
    Q_INVOKABLE void sendCurrentBookToDevice(const QString &deviceId);
    Q_INVOKABLE void triggerSync();
    Q_INVOKABLE void searchMemory(const QString &query);

    Q_INVOKABLE void toggleSaveNarration();
    Q_INVOKABLE void refreshAnnotations();
    Q_INVOKABLE QString rangeText(int startIdx, int endIdx) const;
    Q_INVOKABLE void addAnnotation(const QString &note = QString(), const QString &color = QStringLiteral("yellow"));
    Q_INVOKABLE void addAnnotationRange(int startIdx, int endIdx, const QString &note = QString(), const QString &color = QStringLiteral("yellow"));
    Q_INVOKABLE void addAnnotationQuote(const QString &quote, const QString &note = QString(), const QString &color = QStringLiteral("yellow"), int targetPage = -1, const QString &rectJson = QString());
    Q_INVOKABLE void updateAnnotation(const QString &id, const QString &note, const QString &color);
    Q_INVOKABLE void deleteAnnotation(const QString &id);
    Q_INVOKABLE void exportAnnotationsMarkdown();
    Q_INVOKABLE void refreshToc();
    Q_INVOKABLE void searchBook(const QString &query);
    Q_INVOKABLE void setSearchAllBooks(bool allBooks);
    Q_INVOKABLE void goToPage(int targetPage);
    Q_INVOKABLE void setPlaybackSpeed(double rate);
    Q_INVOKABLE void cyclePlaybackSpeed();
    Q_INVOKABLE void start();
    Q_INVOKABLE void stop();
    Q_INVOKABLE void toggle();
    Q_INVOKABLE void play();
    Q_INVOKABLE void pause();
    Q_INVOKABLE void seek(int position);
    Q_INVOKABLE void nextPart();
    Q_INVOKABLE void previousPart();
    // Reported by the window's media player.
    Q_INVOKABLE void audioStarted();
    Q_INVOKABLE void audioFinished();
    Q_INVOKABLE void audioFailed();
    Q_INVOKABLE void refreshLibrary();
    Q_INVOKABLE void openBook(const QString &id);
    Q_INVOKABLE void openBookAt(const QString &bookId, int fragmentIdx = -1, int targetPage = -1);
    Q_INVOKABLE void ask(const QString &question);
    Q_INVOKABLE void importBook();
    Q_INVOKABLE void importBookPath(const QString &pathOrUrl);
    Q_INVOKABLE void toggleTextView();
    Q_INVOKABLE void refreshModels();
    Q_INVOKABLE void setVoiceMode(const QString &mode);
    Q_INVOKABLE void setSelectedModel(const QString &model);
    Q_INVOKABLE void setProvider(const QString &provider);
    Q_INVOKABLE void connectChatGPT();
    Q_INVOKABLE void disconnectChatGPT();
    Q_INVOKABLE void startRecording();
    Q_INVOKABLE void stopRecording();
    // Real entry point for a transcript: /transcribe's reply calls it, and
    // tests pass synthetic text through the same path. An open command is
    // resolved only against m_library; anything else keeps the previous
    // behavior of filling the question field.
    void handleTranscript(const QString &text);
    Q_INVOKABLE void toggleConversation();
    Q_INVOKABLE void setConversationEnabled(bool enabled);
    // Inyecta un seleccionador de archivos (las pruebas usan uno falso); por
    // defecto se crea PortalFilePicker, que habla con xdg-desktop-portal.
    void setFilePicker(FilePicker *picker);
    // Inyecta una fuente de audio (las pruebas usan una falsa). No se toma
    // propiedad de la instancia.
    void setVoiceInput(VoiceInput *input);

signals:
    void modeChanged();
    void titleChanged();
    void textChanged();
    void positionChanged();
    void sizeChanged();
    void pageChanged();
    void pagesChanged();
    void errorChanged();
    void readyChanged();
    void playingChanged();
    void audioSourceChanged();
    void hasAudioChanged();
    void libraryChanged();
    void answerChanged();
    void textViewChanged();
    void formatChanged();
    void pageImageUrlChanged();
    void bookIdChanged();
    void voiceModeChanged();
    void providerChanged();
    void modelsChanged();
    void accountStatusChanged();
    void recordingChanged();
    void transcriptChanged();
    void commandFeedbackChanged();
    void conversationChanged();
    void audioRequested(const QUrl &source);
    void playbackStarted();
    void serverStopped();
    void narrationSaveChanged();
    void followReaderChanged();
    void highlightChanged();
    void annotationsChanged();
    void tocChanged();
    void searchResultsChanged();
    void searchQueryChanged();
    void searchAllBooksChanged();
    void playbackSpeedChanged();
    void exportedMarkdownChanged();
    void searchRequested(const QString &query);
    void renderOptionsChanged();
    void spreadModeChanged();
    void readingStyleChanged();
    void jumpHistoryChanged();
    void backupChanged();
    void syncPanelChanged();
    void askingChanged();
    void pageBlocksChanged();
    void activeFragmentRangeChanged();
    void pageWordsChanged();
    void tableSummaryTextChanged();

private:
    void readReadiness();
    void loadSample();
    void loadBook(const QString &id);
    void scheduleProgressSave();
    void saveProgress();
    void sendStatsHeartbeat();
    void executeSearchBook(const QString &query);
    void prefetchAdjacentPages(int currentPage);
    QString cacheKeyFor(int pageNum) const;
    QUrl pageUrlFor(int pageNum) const;
    void refreshCurrentPageUrl();
    void executeActions(const QJsonArray &actions);
    void persistPlaybackSpeed(double rate);
    void requestNarration();
    void requestSpeakText(const QString &spoken, int revision);
    void startTableSummary(int position);
    void speakPendingTableSummary(int revision);
    void setTableSummaryText(const QString &text);
    void resetTableSummaryState();
    void refreshPageBlocks(int pageNum);
    void rebuildPageTextAndRange();
    void fetchPageWords(int pageNum);
    void fetchVisiblePageWords();
    void clearPageCaches();
    QVariantList fallbackBlocksForPage(int pageNum) const;
    void pumpNarration();
    void resetNarration();
    QNetworkReply *postNarration(const QString &path, int index, const QString &mode);
    bool writeAudio(const QByteArray &wav);
    void clearAudio();
    void fail(const QString &message);
    void stopServer();
    void refreshAccountStatus();

    void setMode(const QString &mode);
    void setTitle(const QString &title);
    void setParts(const QVariantList &parts);
    void setPosition(int position);
    void setPages(int pages);
    void setError(const QString &error);
    void setReady(bool ready);
    void setPlaying(bool playing);
    void setAudioSource(const QUrl &source);
    void setTextView(bool textView);
    void setFormat(const QString &format);
    void setPageImageUrl(const QUrl &url);
    void setBookId(const QString &id);
    void setCommandFeedback(const QString &feedback);
    void requestHighlight(int page, int position);
    void setHighlight(const QString &highlight);
    void importBook(const QString &path);
    void syncConversationWithMode();

    void setConversationState(const QString &state);
    void setConversationStatus(const QString &status);
    void refreshConversationStatus();
    void beginConversationListening();
    void endConversationListening();
    void cancelConversation(bool keepEnabled);
    void cancelWakeRequest();
    void stopWakeSession();
    void onVoiceChunk(const QByteArray &pcm);
    void onVoiceInputError(const QString &message);
    void pumpWake();
    void beginVoiceQuestion();
    void handleQuestionChunk(const QByteArray &pcm);
    void endVoiceQuestion();
    void requestQuestionTranscription(const QByteArray &pcm, int epoch);
    void askByVoice(const QString &question, int epoch);
    void finishVoiceAnswer();
    void resumeAfterConversation();

    QProcess *m_server = nullptr;
    QTimer m_readyTimeout;
    QByteArray m_stdout;
    QString m_program;
    QStringList m_arguments;
    QString m_directory;
    QNetworkAccessManager *m_network = nullptr;
    QPointer<QNetworkReply> m_speech;
    QTimer m_libraryRefresh;
    QPointer<QNetworkReply> m_libraryReply;
    QUrl m_base;
    QTimer m_narrationRetry;
    QPointer<QNetworkReply> m_backgroundNarration;
    QString m_narrationBook;
    QSet<int> m_prefetched;
    QSet<QString> m_savedVoices;
    int m_prepareIndex = 0;
    bool m_prepareFailed = false;
    bool m_prepareStarted = false;
    int m_saveIndex = -1;
    int m_saveGeneration = 0;
    bool m_narrationSaved = false;

    bool m_starting = false;
    bool m_stopping = false;
    bool m_ready = false;
    bool m_playing = false;
    bool m_hasAudio = false;

    QString m_mode = QStringLiteral("loading");
    QString m_title;
    QString m_error;
    QVariantList m_parts;
    QVariantList m_library;
    QString m_bookId = QStringLiteral("demo");
    QStringList m_models;
    QString m_selectedModel;
    int m_modelsRevision = 0;
    QString m_voiceMode = QStringLiteral("local");
    QString m_provider = QStringLiteral("mock");
    QString m_accountStatus;
    QString m_answer;
    int m_position = 0;
    int m_pages = 1;
    int m_revision = 0;

    QTemporaryDir m_audioDirectory;
    QUrl m_audioSource;
    QString m_audioPath;
    FilePicker *m_filePicker = nullptr;
    bool m_textView = false;
    bool m_recording = false;
    QString m_transcript;
    QString m_commandFeedback;
    QPointer<QIODevice> m_captureDevice;
    class QAudioSource *m_audioCapture = nullptr;
    QByteArray m_pcm;
    QTimer m_captureLimit;
    QString m_format;
    QUrl m_pageImageUrl;

    bool m_followReader = false;
    QString m_highlight;
    QPointer<QNetworkReply> m_highlightReply;
    QTimer m_progressTimer;
    bool m_progressDirty = false;
    QTimer m_statsTimer;
    qint64 m_pageEnteredEpoch = 0;
    int m_lastStatsPage = 0;
    QSet<int> m_prefetchedPages;
    QSet<QString> m_inflightPages;
    std::shared_ptr<PageImageCache> m_pageImageCache;
    bool m_imageProviderRegistered = false;
    bool m_einkMode = false;
    bool m_autocrop = false;
    bool m_spreadMode = false;
    QString m_readingTheme = QStringLiteral("dark");
    int m_readingFontSize = 26;
    double m_readingLineHeight = 1.35;
    QString m_readingFontFamily = QStringLiteral("sans");
    int m_readingWidthCh = 64;
    QString m_readingAlign = QStringLiteral("left");
    QList<int> m_jumpStack;
    QList<int> m_jumpForwardStack;
    QString m_backupStatus;
    bool m_backupBusy = false;
    bool m_backupError = false;
    QVariantList m_devices;
    QVariantList m_memoryResults;
    QVariantMap m_readingStats;
    QString m_syncStatus;
    bool m_asking = false;
    QVariantList m_pageBlocks;
    int m_pageBlocksPage = 0;
    QString m_pageText;
    struct BlockSpan {
        int start = 0;
        int end = 0;
        int docStart = 0;
        int docEnd = 0;
        int fragmentIdx = -1;
    };
    QList<BlockSpan> m_blockSpans;
    int m_activeFragmentStart = -1;
    int m_activeFragmentEnd = -1;
    int m_activeFragmentDocPos = 0;
    QHash<int, QVariantList> m_pageBlocksCache;
    QSet<int> m_inflightPageBlocks;
    QPointer<QNetworkReply> m_pageBlocksReply;
    QHash<int, QVariantMap> m_pageWordsCache;
    QSet<int> m_inflightPageWords;
    enum class TableSummaryPhase { None, Intro, WaitingForSummary, SpeakingSummary };
    TableSummaryPhase m_tableSummaryPhase = TableSummaryPhase::None;
    QString m_tableSummaryText;
    QString m_pendingTableSummary;
    bool m_tableSummaryReady = false;
    int m_tableSummaryPosition = -1;
    int m_lastSummarizedTablePos = -1;
    QPointer<QNetworkReply> m_tableSummaryReply;
    QVariantList m_annotations;
    QVariantList m_toc;
    QVariantList m_searchResults;
    QString m_searchQuery;
    bool m_searchAllBooks = false;
    QString m_pendingJumpBook;
    int m_pendingJumpFragment = -1;
    int m_pendingJumpPage = -1;
    double m_playbackSpeed = 1.0;
    QString m_exportedMarkdown;
    QPointer<QNetworkReply> m_searchReply;
    QTimer m_searchDebounce;
    QString m_pendingSearch;
    VoiceInput *m_voiceInput = nullptr;
    bool m_wakeAvailable = false;
    bool m_conversationEnabled = false;
    QString m_conversationState = QStringLiteral("off");
    QString m_conversationStatus;
    int m_conversationEpoch = 0;
    QString m_conversationBook;
    int m_conversationPosition = 0;
    bool m_conversationReturnPending = false;
    QString m_wakeSession;
    QByteArray m_wakeBuffer;
    QList<QByteArray> m_wakeQueue;
    QPointer<QNetworkReply> m_wakeReply;
    QByteArray m_questionPcm;
    int m_questionElapsedMs = 0;
    int m_questionSilenceMs = 0;
    bool m_questionHeardSpeech = false;
    QTimer m_questionLimit;
};
