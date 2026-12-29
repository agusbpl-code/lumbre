package app.lumbre.reader;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.pdf.PdfRenderer;
import android.net.Uri;
import android.os.Bundle;
import android.os.ParcelFileDescriptor;
import android.provider.OpenableColumns;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import android.util.Xml;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.StringReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLDecoder;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.nio.file.AtomicMoveNotSupportedException;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;
import android.widget.EditText;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.xmlpull.v1.XmlPullParser;
import org.xmlpull.v1.XmlPullParserException;

public final class ReaderActivity extends Activity {
    private static final int BG = 0xff0e0e10;
    private static final int PANEL = 0xff19191d;
    private static final int LINE = 0xff29292f;
    private static final int INK = 0xffe6e6e9;
    private static final int MUTED = 0xffaaaab4;
    private static final int ACCENT = 0xffffd60a;
    private static final int PICK_PDF = 1;
    private static final String PREF_HUB_URL = "lumbre_hub_url";
    private static final String PREF_HUB_TOKEN = "lumbre_hub_token";
    private static final String PREF_PENDING_STATS_EVENTS = "stats.pending_events";
    private static final String DEVICE_ID = "tablet";
    private static final int MAX_HTTP_RESPONSE_BYTES = 256 * 1024;
    private static final int MAX_OPDS_RESPONSE_BYTES = 2 * 1024 * 1024;
    private static final long MAX_PDF_DOWNLOAD_BYTES = 200L * 1024L * 1024L;
    private static final int MAX_PENDING_STATS_EVENTS = 200;
    private static final long MAX_SINGLE_SESSION_SECONDS = 4L * 3600L;
    private static final int HTTP_CONNECT_TIMEOUT_MS = 5000;
    private static final int HTTP_READ_TIMEOUT_MS = 8000;
    private static final int DOWNLOAD_READ_TIMEOUT_MS = 30000;
    private static final DateTimeFormatter ISO_UTC_SECONDS =
        DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss'+00:00'", Locale.US).withZone(ZoneOffset.UTC);

    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Object statsLock = new Object();
    private SharedPreferences library;
    private File books;
    private Book current;
    private int pageIndex;
    private int passageIndex;
    private int revision;
    private long speechRevision;
    private boolean playing;
    private boolean voiceReady;
    private boolean textMode;
    private boolean fitWidth;
    private boolean isResumed;
    private long sessionStartMs;
    private Book sessionBook;
    private int sessionPageIndex;
    private Page page;
    private TextToSpeech voice;
    private LinearLayout shelf;
    private ScrollView viewport;
    private TextView title;
    private TextView position;
    private Button play;
    private Button previous;
    private Button next;
    private Button viewMode;
    private Button fit;

    private record Book(String id, String title) {}
    private record Page(int count, Bitmap image, List<String> passages) {}
    private record QueueItem(String id, String bookId, String title, String downloadUrl) {}

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setStatusBarColor(BG);
        getWindow().setNavigationBarColor(BG);
        library = getSharedPreferences("library", MODE_PRIVATE);
        books = new File(getFilesDir(), "books");
        books.mkdirs();
        textMode = state != null && state.getBoolean("textMode");
        fitWidth = state != null && state.getBoolean("fitWidth");
        buildLayout();
        voice = new TextToSpeech(this, status -> runOnUiThread(() -> {
            if (isDestroyed() || status != TextToSpeech.SUCCESS) return;
            voiceReady = voice.setLanguage(Locale.forLanguageTag("es-AR")) >= 0;
        }));
        voice.setOnUtteranceProgressListener(new UtteranceProgressListener() {
            @Override public void onStart(String id) {}
            @Override public void onDone(String id) {
                runOnUiThread(() -> {
                    if (!playing || !id.equals(Long.toString(speechRevision))) return;
                    if (passageIndex + 1 < page.passages().size()) {
                        passageIndex++;
                        savePosition();
                        if (textMode) showPage();
                        speak();
                    } else if (pageIndex + 1 < page.count()) {
                        flushReadingSession();
                        pageIndex++;
                        passageIndex = 0;
                        loadPage();
                    } else {
                        pause();
                    }
                });
            }
            @Override public void onError(String id) {
                runOnUiThread(() -> {
                    if (id.equals(Long.toString(speechRevision))) {
                        pause();
                        toast("No se pudo reproducir la narración.");
                    }
                });
            }
        });
        String id = library.getString("last", "");
        String name = library.getString("name." + id, null);
        if (name != null) open(new Book(id, name));
    }

    private void buildLayout() {
        LinearLayout root = column(BG);
        root.setOnApplyWindowInsetsListener((view, insets) -> {
            var bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom);
            return insets;
        });
        setContentView(root);

        LinearLayout header = row();
        header.setPadding(dp(20), dp(8), dp(16), dp(8));
        TextView brand = label("Lumbre", 23, ACCENT);
        brand.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        header.addView(brand, new LinearLayout.LayoutParams(0, -2, 1));
        if (getResources().getConfiguration().screenWidthDp < 720) {
            header.addView(button("Biblioteca", false, this::showLibrary));
        }
        header.addView(button("Sync", false, this::promptAndSyncHub));
        header.addView(button("Importar PDF", true, this::pickPdf));
        root.addView(header);
        separator(root);

        LinearLayout body = row();
        root.addView(body, new LinearLayout.LayoutParams(-1, 0, 1));
        if (getResources().getConfiguration().screenWidthDp >= 720) {
            ScrollView sidebar = new ScrollView(this);
            sidebar.setFillViewport(true);
            shelf = column(PANEL);
            shelf.setPadding(dp(14), dp(18), dp(14), dp(18));
            sidebar.addView(shelf);
            body.addView(sidebar, new LinearLayout.LayoutParams(dp(247), -1));
            refreshShelf();
        }

        LinearLayout reader = column(BG);
        body.addView(reader, new LinearLayout.LayoutParams(0, -1, 1));
        title = label("", 18, INK);
        title.setSingleLine(true);
        title.setEllipsize(android.text.TextUtils.TruncateAt.END);
        title.setPadding(dp(20), dp(12), dp(20), dp(12));
        title.setVisibility(View.GONE);
        reader.addView(title);
        viewport = new ScrollView(this);
        viewport.setFillViewport(true);
        viewport.addOnLayoutChangeListener((view, left, top, right, bottom, oldLeft, oldTop, oldRight, oldBottom) -> {
            if (page != null && !textMode && (right - left != oldRight - oldLeft || bottom - top != oldBottom - oldTop)) {
                viewport.post(this::showPage);
            }
        });
        reader.addView(viewport, new LinearLayout.LayoutParams(-1, 0, 1));
        message("Tu biblioteca empieza acá", "Importá un PDF para leerlo o escucharlo.");
        separator(reader);

        LinearLayout controls = row();
        controls.setGravity(Gravity.CENTER);
        controls.setPadding(dp(4), dp(4), dp(4), dp(4));
        previous = button("‹", false, () -> navigate(-1));
        previous.setContentDescription("Página anterior");
        next = button("›", false, () -> navigate(1));
        next.setContentDescription("Página siguiente");
        position = label("—", 14, MUTED);
        position.setGravity(Gravity.CENTER);
        position.setOnClickListener(v -> jump());
        play = button("Escuchar", true, this::togglePlayback);
        viewMode = button("Texto", false, () -> {
            textMode = !textMode;
            updateControls();
            showPage();
        });
        fit = button("Ancho", false, () -> {
            fitWidth = !fitWidth;
            updateControls();
            showPage();
        });
        controls.addView(previous);
        controls.addView(position, new LinearLayout.LayoutParams(dp(74), dp(48)));
        controls.addView(next);
        controls.addView(fit);
        controls.addView(viewMode);
        controls.addView(play);
        reader.addView(controls);
        updateControls();
    }

    private void pickPdf() {
        Intent picker = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        picker.setType("application/pdf");
        picker.addCategory(Intent.CATEGORY_OPENABLE);
        startActivityForResult(picker, PICK_PDF);
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request != PICK_PDF || result != RESULT_OK || data == null || data.getData() == null) return;
        Uri uri = data.getData();
        worker.execute(() -> importPdf(uri));
    }

    private void importPdf(Uri uri) {
        String name = "Documento PDF";
        try (Cursor cursor = getContentResolver().query(uri,
                new String[] { OpenableColumns.DISPLAY_NAME }, null, null, null)) {
            if (cursor != null && cursor.moveToFirst() && !cursor.isNull(0)) name = cursor.getString(0);
        } catch (RuntimeException ignored) {
            // Some document providers expose no display name.
        }
        Book book = new Book(UUID.randomUUID().toString(), name);
        File target = file(book);
        try (InputStream stream = getContentResolver().openInputStream(uri)) {
            if (stream == null) throw new IOException("Documento inaccesible");
            Files.copy(stream, target.toPath());
            try (PdfRenderer pdf = renderer(book)) {
                if (pdf.getPageCount() == 0) throw new IOException("Documento vacío");
            }
        } catch (IOException | RuntimeException error) {
            target.delete();
            runOnUiThread(() -> toast("No se pudo importar. Revisá si el PDF está protegido o dañado."));
            return;
        }
        library.edit().putString("name." + book.id(), book.title()).apply();
        runOnUiThread(() -> {
            if (isDestroyed()) return;
            refreshShelf();
            open(book);
        });
    }

    private List<Book> catalog() {
        List<Book> result = new ArrayList<>();
        library.getAll().forEach((key, value) -> {
            if (key.startsWith("name.") && value instanceof String name) {
                Book book = new Book(key.substring(5), name);
                if (file(book).isFile()) result.add(book);
            }
        });
        result.sort((a, b) -> a.title().compareToIgnoreCase(b.title()));
        return result;
    }

    private void refreshShelf() {
        if (shelf == null) return;
        shelf.removeAllViews();
        TextView heading = label("Biblioteca", 18, INK);
        heading.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        heading.setPadding(dp(10), 0, dp(10), dp(14));
        shelf.addView(heading);
        for (Book book : catalog()) {
            Button item = button(book.title(), current != null && book.id().equals(current.id()), () -> open(book));
            item.setGravity(Gravity.START | Gravity.CENTER_VERTICAL);
            shelf.addView(item, new LinearLayout.LayoutParams(-1, -2));
        }
    }

    private void showLibrary() {
        List<Book> list = catalog();
        new AlertDialog.Builder(this).setTitle("Biblioteca")
            .setItems(list.stream().map(Book::title).toArray(String[]::new), (dialog, index) -> open(list.get(index)))
            .setPositiveButton("Importar PDF", (dialog, which) -> pickPdf()).show();
    }

    private File file(Book book) { return new File(books, book.id() + ".pdf"); }

    private PdfRenderer renderer(Book book) throws IOException {
        return renderer(file(book));
    }

    private PdfRenderer renderer(File target) throws IOException {
        ParcelFileDescriptor descriptor = ParcelFileDescriptor.open(target, ParcelFileDescriptor.MODE_READ_ONLY);
        try {
            return new PdfRenderer(descriptor);
        } catch (IOException | RuntimeException error) {
            descriptor.close();
            throw error;
        }
    }

    private void open(Book book) {
        flushReadingSession();
        pause();
        current = book;
        pageIndex = library.getInt("page." + book.id(), 0);
        passageIndex = library.getInt("passage." + book.id(), 0);
        title.setText(book.title());
        title.setVisibility(View.VISIBLE);
        library.edit().putString("last", book.id()).apply();
        refreshShelf();
        loadPage();
    }

    private void loadPage() {
        loadPage(true);
    }

    private void loadPage(boolean persistLocal) {
        int request = ++revision;
        Book book = current;
        int requestedPage = pageIndex;
        page = null;
        updateControls();
        message("Abriendo página…", "");
        worker.execute(() -> {
            try (PdfRenderer pdf = renderer(book)) {
                int index = Math.max(0, Math.min(requestedPage, pdf.getPageCount() - 1));
                try (PdfRenderer.Page source = pdf.openPage(index)) {
                    float scale = 1800f / Math.max(source.getWidth(), source.getHeight());
                    Bitmap bitmap = Bitmap.createBitmap(Math.max(1, Math.round(source.getWidth() * scale)),
                            Math.max(1, Math.round(source.getHeight() * scale)), Bitmap.Config.ARGB_8888);
                    bitmap.eraseColor(Color.WHITE);
                    source.render(bitmap, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY);
                    List<String> passages = new ArrayList<>();
                    for (var content : source.getTextContents()) {
                        for (String fragment : content.getText().strip().split("(?<=[.!?])\\s+|\\n{2,}")) {
                            String sentence = fragment.replaceAll("\\s+", " ").strip();
                            while (sentence.length() > 1000) {
                                int end = sentence.lastIndexOf(' ', 1000);
                                if (end < 1) end = 1000;
                                passages.add(sentence.substring(0, end));
                                sentence = sentence.substring(end).strip();
                            }
                            if (!sentence.isEmpty()) passages.add(sentence);
                        }
                    }
                    Page loaded = new Page(pdf.getPageCount(), bitmap, passages);
                    runOnUiThread(() -> {
                        if (request != revision || isDestroyed()) {
                            bitmap.recycle();
                            return;
                        }
                        pageIndex = index;
                        page = loaded;
                        passageIndex = Math.max(0, Math.min(passageIndex, passages.size() - 1));
                        if (persistLocal) {
                            savePosition();
                        } else {
                            library.edit()
                                .putInt("page." + book.id(), pageIndex)
                                .putInt("passage." + book.id(), passageIndex)
                                .putInt("totalPages." + book.id(), loaded.count())
                                .apply();
                        }
                        updateControls();
                        showPage();
                        startReadingSession();
                        if (playing) speak();
                    });
                }
            } catch (IOException | RuntimeException error) {
                runOnUiThread(() -> {
                    if (request != revision || isDestroyed()) return;
                    pause();
                    message("No pudimos abrir esta página", "Elegí un documento desde la biblioteca.");
                });
            }
        });
    }

    private void showPage() {
        if (page == null) return;
        viewport.removeAllViews();
        if (textMode) {
            if (page.passages().isEmpty()) {
                message("Esta página no contiene texto seleccionable", "Podés seguir leyendo en la vista de página.");
                return;
            }
            LinearLayout text = column(BG);
            text.setPadding(dp(24), dp(16), dp(24), dp(36));
            View active = null;
            for (int i = 0; i < page.passages().size(); i++) {
                int selected = i;
                TextView line = label(page.passages().get(i), 20, i == passageIndex ? ACCENT : INK);
                line.setLineSpacing(dp(7), 1);
                line.setPadding(dp(12), dp(9), dp(12), dp(9));
                if (i == passageIndex) {
                    line.setBackground(shape(PANEL, 8));
                    active = line;
                }
                line.setOnClickListener(v -> {
                    passageIndex = selected;
                    savePosition();
                    showPage();
                    if (playing) speak();
                });
                text.addView(line);
            }
            viewport.addView(text);
            if (active != null) {
                View mark = active;
                viewport.post(() -> {
                    if (text.getParent() == viewport) viewport.smoothScrollTo(0, Math.max(0, mark.getTop() - dp(40)));
                });
            }
        } else {
            ImageView image = new ImageView(this);
            image.setAdjustViewBounds(true);
            image.setScaleType(ImageView.ScaleType.FIT_START);
            image.setImageBitmap(page.image());
            image.setContentDescription("Página " + (pageIndex + 1));
            FrameLayout padding = new FrameLayout(this);
            padding.setPadding(dp(16), dp(4), dp(16), dp(16));
            int availableWidth = Math.max(1, viewport.getWidth() - dp(32));
            int availableHeight = Math.max(1, viewport.getHeight() - dp(20));
            float aspect = (float) page.image().getWidth() / page.image().getHeight();
            int width = fitWidth ? availableWidth : Math.min(availableWidth, Math.max(1, Math.round(availableHeight * aspect)));
            padding.addView(image, new FrameLayout.LayoutParams(width, -2, Gravity.TOP | Gravity.CENTER_HORIZONTAL));
            viewport.addView(padding);
            viewport.scrollTo(0, 0);
        }
    }

    private void navigate(int offset) {
        if (page == null) return;
        int destination = pageIndex + offset;
        if (destination >= 0 && destination < page.count()) goTo(destination);
    }

    private void jump() {
        if (page == null) return;
        int count = page.count();
        android.widget.EditText input = new android.widget.EditText(this);
        input.setInputType(android.text.InputType.TYPE_CLASS_NUMBER);
        input.setHint("1–" + count);
        new AlertDialog.Builder(this).setTitle("Ir a página").setView(input)
            .setNegativeButton("Cancelar", null)
            .setPositiveButton("Ir", (dialog, button) -> {
                try {
                    int index = Integer.parseInt(input.getText().toString()) - 1;
                    if (index >= 0 && index < count) {
                        goTo(index);
                        return;
                    }
                } catch (NumberFormatException ignored) {}
                toast("Ingresá una página entre 1 y " + count + ".");
            }).show();
    }

    private void goTo(int index) {
        flushReadingSession();
        pause();
        pageIndex = index;
        passageIndex = 0;
        loadPage();
    }

    private void savePosition() {
        if (current == null) return;
        String id = current.id();
        long nowSec = System.currentTimeMillis() / 1000L;
        SharedPreferences.Editor editor = library.edit()
            .putInt("page." + id, pageIndex)
            .putInt("passage." + id, passageIndex)
            .putLong("updated." + id, nowSec)
            .putBoolean("dirty." + id, true);
        if (page != null) editor.putInt("totalPages." + id, page.count());
        editor.apply();
    }

    private void togglePlayback() {
        if (playing) {
            pause();
        } else if (!voiceReady) {
            toast("Activá una voz en español en los ajustes de síntesis de Android.");
        } else if (page != null) {
            playing = true;
            speak();
        }
    }

    private void speak() {
        if (page == null || page.passages().isEmpty()) {
            pause();
            toast("Esta página no tiene texto para narrar.");
            return;
        }
        int status = voice.speak(page.passages().get(passageIndex), TextToSpeech.QUEUE_FLUSH,
                null, Long.toString(++speechRevision));
        if (status != TextToSpeech.SUCCESS) {
            pause();
            toast("No se pudo iniciar la narración.");
        }
        updateControls();
    }

    private void pause() {
        playing = false;
        speechRevision++;
        if (voice != null) voice.stop();
        if (play != null) updateControls();
    }

    private void updateControls() {
        boolean ready = page != null;
        previous.setEnabled(ready && pageIndex > 0);
        next.setEnabled(ready && pageIndex + 1 < page.count());
        position.setText(ready ? (pageIndex + 1) + " / " + page.count() : "—");
        position.setEnabled(ready);
        play.setEnabled(playing || (ready && !page.passages().isEmpty()));
        play.setText(playing ? "Pausar" : "Escuchar");
        fit.setEnabled(ready && !textMode);
        fit.setText(fitWidth ? "Ajustar" : "Ancho");
        viewMode.setEnabled(ready);
        viewMode.setText(textMode ? "Página" : "Texto");
    }

    private void message(String heading, String description) {
        viewport.removeAllViews();
        LinearLayout empty = column(BG);
        empty.setGravity(Gravity.CENTER);
        empty.setPadding(dp(24), dp(32), dp(24), dp(32));
        TextView headline = label(heading, 24, INK);
        headline.setGravity(Gravity.CENTER);
        empty.addView(headline);
        if (!description.isEmpty()) {
            TextView detail = label(description, 16, MUTED);
            detail.setGravity(Gravity.CENTER);
            detail.setPadding(0, dp(10), 0, 0);
            empty.addView(detail);
        }
        viewport.addView(empty);
    }

    private LinearLayout column(int color) {
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setBackgroundColor(color);
        return layout;
    }

    private LinearLayout row() {
        LinearLayout layout = new LinearLayout(this);
        layout.setGravity(Gravity.CENTER_VERTICAL);
        return layout;
    }

    private void separator(LinearLayout layout) {
        View line = new View(this);
        line.setBackgroundColor(LINE);
        layout.addView(line, new LinearLayout.LayoutParams(-1, dp(1)));
    }

    private TextView label(String text, int size, int color) {
        TextView label = new TextView(this);
        label.setText(text);
        label.setTextSize(size);
        label.setTextColor(color);
        return label;
    }

    private GradientDrawable shape(int color, int radius) {
        GradientDrawable background = new GradientDrawable();
        background.setColor(color);
        background.setCornerRadius(dp(radius));
        return background;
    }

    private Button button(String text, boolean accent, Runnable action) {
        Button button = new Button(this);
        button.setAllCaps(false);
        button.setTextSize(14);
        button.setMinWidth(dp(48));
        button.setMinimumWidth(dp(48));
        button.setMinimumHeight(dp(48));
        button.setPadding(dp(12), dp(4), dp(12), dp(4));
        button.setText(text);
        button.setTextColor(new android.content.res.ColorStateList(
            new int[][] {new int[] {-android.R.attr.state_enabled}, new int[0]},
            new int[] {0xff74747e, accent ? BG : INK}));
        button.setBackground(new android.graphics.drawable.RippleDrawable(
            android.content.res.ColorStateList.valueOf(0x55aaaaaa),
            shape(accent ? ACCENT : PANEL, 12), null));
        button.setOnClickListener(v -> action.run());
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-2, -2);
        lp.setMargins(dp(3), dp(3), dp(3), dp(3));
        button.setLayoutParams(lp);
        return button;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private void promptAndSyncHub() {
        String savedUrl = library.getString(PREF_HUB_URL, "");
        String savedToken = library.getString(PREF_HUB_TOKEN, "");
        LinearLayout form = new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);
        form.setPadding(dp(20), dp(12), dp(20), dp(4));

        EditText urlInput = new EditText(this);
        urlInput.setHint("http://192.168.0.10:8788");
        urlInput.setSingleLine(true);
        urlInput.setText(savedUrl);
        form.addView(urlInput);

        EditText tokenInput = new EditText(this);
        tokenInput.setHint("Token de hub (opcional)");
        tokenInput.setSingleLine(true);
        tokenInput.setInputType(android.text.InputType.TYPE_CLASS_TEXT
            | android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD);
        tokenInput.setText(savedToken);
        LinearLayout.LayoutParams tokenLp = new LinearLayout.LayoutParams(-1, -2);
        tokenLp.topMargin = dp(10);
        form.addView(tokenInput, tokenLp);

        new AlertDialog.Builder(this)
            .setTitle("Sincronizar con Hub Lumbre")
            .setView(form)
            .setPositiveButton("Sincronizar", (d, w) -> {
                String url = urlInput.getText().toString().trim();
                if (!url.startsWith("http://") && !url.startsWith("https://")) {
                    toast("Ingresá una URL http:// válida.");
                    return;
                }
                while (url.endsWith("/")) url = url.substring(0, url.length() - 1);
                String token = tokenInput.getText().toString().trim();
                if (!token.isEmpty() && !isValidHubToken(token)) {
                    toast("Token de hub inválido: no se permiten espacios ni caracteres de control.");
                    return;
                }
                SharedPreferences.Editor editor = library.edit().putString(PREF_HUB_URL, url);
                if (token.isEmpty()) editor.remove(PREF_HUB_TOKEN);
                else editor.putString(PREF_HUB_TOKEN, token);
                editor.apply();
                final String hub = url;
                final String hubToken = token;
                final String openBookId = current != null ? current.id() : null;
                syncWithHub(hub, hubToken, openBookId);
            })
            .setNegativeButton("Cancelar", null)
            .show();
    }

    private void syncWithHub(String hubUrl, String hubToken, String openBookId) {
        flushReadingSession();
        startReadingSession();
        List<String> dirtyIds = new ArrayList<>();
        for (Map.Entry<String, ?> entry : library.getAll().entrySet()) {
            String key = entry.getKey();
            if (key.startsWith("dirty.") && Boolean.TRUE.equals(entry.getValue())) {
                dirtyIds.add(key.substring(6));
            }
        }
        worker.execute(() -> {
            int synced = 0;
            int failed = 0;
            boolean offline = false;
            boolean[] unauthorized = new boolean[1];
            for (String bookId : dirtyIds) {
                int savedPageIndex = Math.max(0, library.getInt("page." + bookId, 0));
                int savedPassage = Math.max(0, library.getInt("passage." + bookId, 0));
                int totalPages = Math.max(0, library.getInt("totalPages." + bookId, 0));
                long updatedAt = library.getLong("updated." + bookId, 0L);
                try {
                    boolean ok = pushStateToHub(hubUrl, hubToken, bookId, savedPageIndex + 1, totalPages,
                        savedPassage, updatedAt, unauthorized);
                    if (unauthorized[0]) {
                        failed++;
                        break;
                    }
                    if (ok) synced++;
                    else failed++;
                } catch (IOException ex) {
                    offline = true;
                    failed++;
                    break;
                }
            }
            if (unauthorized[0]) {
                notifyUnauthorized();
                return;
            }
            if (!offline) {
                try {
                    if (!flushStatsToHub(hubUrl, hubToken, unauthorized)) failed++;
                } catch (IOException ex) {
                    offline = true;
                }
            }
            if (unauthorized[0]) {
                notifyUnauthorized();
                return;
            }
            if (offline) {
                int pendingCount = dirtyIds.size() - synced;
                runOnUiThread(() -> toast("Sin conexión con el hub (modo offline). " + pendingCount + " cambio(s) pendiente(s)."));
                return;
            }
            if (synced > 0 && failed == 0) {
                int count = synced;
                runOnUiThread(() -> toast(count == 1
                    ? "Progreso sincronizado con el hub."
                    : count + " libros sincronizados con el hub."));
            } else if (failed > 0) {
                int okCount = synced;
                int failCount = failed;
                runOnUiThread(() -> toast("Sincronizados " + okCount + ", fallaron " + failCount + "."));
            }
            if (openBookId != null) {
                pullHubState(hubUrl, hubToken, openBookId, unauthorized);
                if (unauthorized[0]) {
                    notifyUnauthorized();
                    return;
                }
            }
            pullHubQueue(hubUrl, hubToken, unauthorized);
            if (unauthorized[0]) {
                notifyUnauthorized();
            }
        });
    }

    private boolean pushStateToHub(String hubUrl, String hubToken, String bookId, int pageNum, int totalPages,
                                   int position, long updatedAtSec, boolean[] unauthorized) throws IOException {
        HttpURLConnection conn = null;
        try {
            double pct = totalPages > 0 ? Math.min(100.0, (pageNum * 100.0) / totalPages) : 0.0;
            StringBuilder json = new StringBuilder();
            json.append("{\"book_id\":\"").append(escapeJson(bookId))
                .append("\",\"device_id\":\"").append(DEVICE_ID)
                .append("\",\"position\":").append(Math.max(0, position))
                .append(",\"page\":").append(Math.max(1, pageNum))
                .append(",\"percent\":").append(String.format(Locale.US, "%.1f", pct));
            if (updatedAtSec > 0L) {
                String iso = ISO_UTC_SECONDS.format(Instant.ofEpochSecond(updatedAtSec));
                json.append(",\"updated_at\":\"").append(iso).append("\"");
            }
            json.append("}");
            conn = openHubConnection(new URL(hubUrl + "/api/sync/state"), "POST", hubUrl, hubToken);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json");
            byte[] body = json.toString().getBytes(StandardCharsets.UTF_8);
            try (OutputStream os = conn.getOutputStream()) {
                os.write(body);
            }
            int code = conn.getResponseCode();
            if (code == HttpURLConnection.HTTP_UNAUTHORIZED) {
                unauthorized[0] = true;
                return false;
            }
            if (code >= 200 && code < 300) {
                try (InputStream is = conn.getInputStream()) {
                    readResponseCapped(is, MAX_HTTP_RESPONSE_BYTES);
                } catch (IOException ignored) {
                    // Server accepted the state; ignore response body read errors.
                }
                long currentUpdated = library.getLong("updated." + bookId, 0L);
                if (currentUpdated <= updatedAtSec) {
                    library.edit().putBoolean("dirty." + bookId, false).apply();
                }
                return true;
            }
            return false;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private void pullHubState(String hubUrl, String hubToken, String bookId, boolean[] unauthorized) {
        HttpURLConnection conn = null;
        try {
            String encoded = URLEncoder.encode(bookId, StandardCharsets.UTF_8);
            conn = openHubConnection(new URL(hubUrl + "/api/sync/state?book_id=" + encoded), "GET", hubUrl, hubToken);
            int code = conn.getResponseCode();
            if (code == HttpURLConnection.HTTP_UNAUTHORIZED) {
                unauthorized[0] = true;
                return;
            }
            if (code < 200 || code >= 300) return;
            String text;
            try (InputStream is = conn.getInputStream()) {
                text = readResponseCapped(is, MAX_HTTP_RESPONSE_BYTES);
            }
            JSONObject root = new JSONObject(text);
            JSONArray states = root.optJSONArray("states");
            if (states == null || states.length() == 0) return;
            long bestUpdated = 0L;
            int bestPage = 0;
            int bestPos = 0;
            boolean found = false;
            for (int i = 0; i < states.length(); i++) {
                JSONObject item = states.optJSONObject(i);
                if (item == null) continue;
                String itemBookId = item.optString("book_id", "");
                if (!bookId.equals(itemBookId)) continue;
                long itemUpdated = parseUpdatedAtEpochSeconds(item.optString("updated_at", ""));
                int itemPage = Math.max(1, item.optInt("page", 1));
                int itemPos = Math.max(0, item.optInt("position", 0));
                if (!found || itemUpdated > bestUpdated || (itemUpdated == bestUpdated && itemPage > bestPage)) {
                    found = true;
                    bestUpdated = itemUpdated;
                    bestPage = itemPage;
                    bestPos = itemPos;
                }
            }
            if (!found) return;
            final long remoteUpdated = bestUpdated;
            final int remotePage = bestPage;
            final int remotePos = bestPos;
            runOnUiThread(() -> {
                if (isDestroyed() || current == null || !bookId.equals(current.id())) return;
                long localUpdated = library.getLong("updated." + bookId, 0L);
                int localPageNum = pageIndex + 1;
                boolean hubNewer = (localUpdated > 0L && remoteUpdated > localUpdated)
                    || (localUpdated == 0L && remotePage > localPageNum);
                if (!hubNewer) return;
                int targetPage = Math.max(0, remotePage - 1);
                if (page != null) targetPage = Math.min(targetPage, page.count() - 1);
                flushReadingSession();
                pause();
                pageIndex = targetPage;
                passageIndex = Math.max(0, remotePos);
                long savedUpdated = remoteUpdated > 0L ? remoteUpdated : (System.currentTimeMillis() / 1000L);
                library.edit()
                    .putInt("page." + bookId, pageIndex)
                    .putInt("passage." + bookId, passageIndex)
                    .putLong("updated." + bookId, savedUpdated)
                    .putBoolean("dirty." + bookId, false)
                    .apply();
                loadPage(false);
                toast("Progreso actualizado desde el hub (pág. " + (targetPage + 1) + ").");
            });
        } catch (IOException | JSONException ignored) {
            // Offline-first: ignore unreachable hub or malformed payload.
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private void pullHubQueue(String hubUrl, String hubToken, boolean[] unauthorized) {
        HttpURLConnection conn = null;
        try {
            conn = openHubConnection(
                new URL(hubUrl + "/api/devices/" + DEVICE_ID + "/queue?status=pending"),
                "GET", hubUrl, hubToken);
            int code = conn.getResponseCode();
            if (code == HttpURLConnection.HTTP_UNAUTHORIZED) {
                unauthorized[0] = true;
                return;
            }
            if (code < 200 || code >= 300) return;
            String text;
            try (InputStream is = conn.getInputStream()) {
                text = readResponseCapped(is, MAX_HTTP_RESPONSE_BYTES);
            }
            JSONObject root = new JSONObject(text);
            JSONArray queue = root.optJSONArray("queue");
            List<QueueItem> pendingItems = new ArrayList<>();
            if (queue != null) {
                for (int i = 0; i < queue.length(); i++) {
                    JSONObject item = queue.optJSONObject(i);
                    if (item == null) continue;
                    if (!"pending".equals(item.optString("status", ""))) continue;
                    String itemId = item.optString("id", "").trim();
                    String itemBookId = item.optString("book_id", "").trim();
                    String itemTitle = item.optString("title", "").trim();
                    if (itemTitle.isEmpty()) itemTitle = itemBookId;
                    if (itemTitle.isEmpty()) itemTitle = "Sin título";
                    String downloadUrl = item.optString("download_url", "").trim();
                    if (downloadUrl.isEmpty()) downloadUrl = item.optString("downloadUrl", "").trim();
                    pendingItems.add(new QueueItem(itemId, itemBookId, itemTitle, downloadUrl));
                }
            }
            runOnUiThread(() -> {
                if (isDestroyed()) return;
                if (pendingItems.isEmpty()) {
                    toast("Cola al día: sin libros pendientes.");
                } else {
                    String[] labels = new String[pendingItems.size()];
                    for (int i = 0; i < pendingItems.size(); i++) {
                        labels[i] = pendingItems.get(i).title();
                    }
                    new AlertDialog.Builder(this)
                        .setTitle("Cola pendiente (" + pendingItems.size() + ")")
                        .setItems(labels, (dialog, which) -> {
                            QueueItem selected = pendingItems.get(which);
                            toast("Descargando «" + selected.title() + "»…");
                            worker.execute(() -> downloadQueueItem(hubUrl, hubToken, selected));
                        })
                        .setPositiveButton("Cerrar", null)
                        .show();
                }
            });
        } catch (IOException | JSONException ignored) {
            // Offline-first: ignore silently when hub is unreachable or response is invalid.
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private void downloadQueueItem(String hubUrl, String hubToken, QueueItem item) {
        String safeBookId = sanitizeBookId(item.bookId());
        if (safeBookId.isEmpty()) safeBookId = sanitizeBookId(item.id());
        if (safeBookId.isEmpty()) safeBookId = UUID.randomUUID().toString();
        String displayTitle = item.title().trim().isEmpty() ? safeBookId : item.title().trim();

        File tempFile = null;
        HttpURLConnection conn = null;
        boolean[] unauthorized = new boolean[1];
        try {
            String rawDownloadUrl = item.downloadUrl();
            if (rawDownloadUrl.isEmpty()) {
                rawDownloadUrl = fetchOpdsDownloadUrl(hubUrl, hubToken, item.title(), item.bookId(), unauthorized);
                if (unauthorized[0]) {
                    notifyUnauthorized();
                    return;
                }
                if (rawDownloadUrl == null || rawDownloadUrl.isEmpty()) {
                    runOnUiThread(() -> toast("No se encontró «" + displayTitle + "» en el catálogo del hub."));
                    return;
                }
            }
            URL resolved = resolveAllowedHttpUrl(hubUrl, rawDownloadUrl);
            File target = new File(books, safeBookId + ".pdf");
            File canonicalBooks = books.getCanonicalFile();
            File canonicalTarget = target.getCanonicalFile();
            if (!canonicalTarget.getPath().startsWith(canonicalBooks.getPath() + File.separator)) {
                throw new IOException("Ruta de destino inválida.");
            }

            URL currentUrl = resolved;
            int code = -1;
            for (int hop = 0; hop <= 5; hop++) {
                conn = openHubConnection(currentUrl, "GET", hubUrl, hubToken);
                conn.setReadTimeout(DOWNLOAD_READ_TIMEOUT_MS);
                code = conn.getResponseCode();
                if (isRedirectStatus(code)) {
                    String location = conn.getHeaderField("Location");
                    conn.disconnect();
                    conn = null;
                    if (location == null || location.trim().isEmpty() || hop == 5) {
                        throw new IOException("Redirección inválida.");
                    }
                    URL nextUrl = resolveAllowedHttpUrl(currentUrl.toString(), location);
                    currentUrl = nextUrl;
                    continue;
                }
                break;
            }
            String finalProtocol = currentUrl.getProtocol() != null
                ? currentUrl.getProtocol().toLowerCase(Locale.US) : "";
            if (!"http".equals(finalProtocol) && !"https".equals(finalProtocol)) {
                throw new IOException("Esquema de redirección no permitido.");
            }
            if (code == HttpURLConnection.HTTP_UNAUTHORIZED) {
                notifyUnauthorized();
                return;
            }
            if (code < 200 || code >= 300) {
                throw new IOException("HTTP " + code);
            }

            tempFile = File.createTempFile("dl-" + safeBookId + "-", ".part", books);
            try (InputStream is = conn.getInputStream();
                 FileOutputStream fos = new FileOutputStream(tempFile)) {
                byte[] buf = new byte[16384];
                long total = 0L;
                int n;
                while ((n = is.read(buf)) != -1) {
                    total += n;
                    if (total > MAX_PDF_DOWNLOAD_BYTES) {
                        throw new IOException("El archivo excede el límite permitido.");
                    }
                    fos.write(buf, 0, n);
                }
                fos.getFD().sync();
            }

            try (PdfRenderer pdf = renderer(tempFile)) {
                if (pdf.getPageCount() <= 0) {
                    throw new IOException("PDF vacío.");
                }
            } catch (IOException | RuntimeException ex) {
                runOnUiThread(() -> toast("El archivo descargado no es un PDF válido."));
                return;
            }

            try {
                Files.move(tempFile.toPath(), canonicalTarget.toPath(),
                    StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
            } catch (AtomicMoveNotSupportedException ignored) {
                Files.move(tempFile.toPath(), canonicalTarget.toPath(),
                    StandardCopyOption.REPLACE_EXISTING);
            }
            tempFile = null;

            final Book downloadedBook = new Book(safeBookId, displayTitle);
            library.edit().putString("name." + safeBookId, displayTitle).apply();

            boolean confirmed = false;
            if (!item.id().isEmpty()) {
                try {
                    confirmed = postQueueItemStatus(hubUrl, hubToken, item.id(), "downloaded", unauthorized);
                } catch (IOException ignored) {
                    confirmed = false;
                }
            }
            final boolean authFailed = unauthorized[0];
            final String msg = confirmed || item.id().isEmpty()
                ? "Descargado «" + displayTitle + "»."
                : "Descargado «" + displayTitle + "» (pendiente de confirmar en el hub).";
            runOnUiThread(() -> {
                if (isDestroyed()) return;
                refreshShelf();
                open(downloadedBook);
                toast(authFailed ? "Token de hub requerido o inválido." : msg);
            });
        } catch (IOException | RuntimeException ex) {
            runOnUiThread(() -> toast("No se pudo descargar «" + displayTitle + "»."));
        } finally {
            if (conn != null) conn.disconnect();
            if (tempFile != null && tempFile.exists()) tempFile.delete();
        }
    }

    private String fetchOpdsDownloadUrl(String hubUrl, String hubToken, String targetTitle,
                                        String targetBookId, boolean[] unauthorized) throws IOException {
        HttpURLConnection conn = null;
        try {
            URL opdsUrl = resolveAllowedHttpUrl(hubUrl, "/opds");
            conn = openHubConnection(opdsUrl, "GET", hubUrl, hubToken);
            int code = conn.getResponseCode();
            if (code == HttpURLConnection.HTTP_UNAUTHORIZED) {
                unauthorized[0] = true;
                return null;
            }
            if (code < 200 || code >= 300) return null;
            String xml;
            try (InputStream is = conn.getInputStream()) {
                xml = readResponseCapped(is, MAX_OPDS_RESPONSE_BYTES);
            }
            return findOpdsDownloadUrl(xml, targetTitle, targetBookId);
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private static String findOpdsDownloadUrl(String xml, String targetTitle, String targetBookId)
            throws IOException {
        String normTitle = normalizeForMatch(targetTitle);
        String normBookId = normalizeForMatch(targetBookId);
        String exactTitleHref = null;
        String exactIdHref = null;
        String partialHref = null;
        try {
            XmlPullParser parser = Xml.newPullParser();
            parser.setFeature(XmlPullParser.FEATURE_PROCESS_NAMESPACES, false);
            parser.setInput(new StringReader(xml));

            boolean inEntry = false;
            boolean inTitle = false;
            StringBuilder entryTitle = new StringBuilder();
            String entryAcqHref = null;
            String entryPdfHref = null;

            int event = parser.getEventType();
            while (event != XmlPullParser.END_DOCUMENT) {
                if (event == XmlPullParser.START_TAG) {
                    String tag = localTagName(parser.getName());
                    if ("entry".equals(tag)) {
                        inEntry = true;
                        inTitle = false;
                        entryTitle.setLength(0);
                        entryAcqHref = null;
                        entryPdfHref = null;
                    } else if (inEntry && "title".equals(tag)) {
                        inTitle = true;
                        entryTitle.setLength(0);
                    } else if (inEntry && "link".equals(tag)) {
                        String rel = parser.getAttributeValue(null, "rel");
                        String href = parser.getAttributeValue(null, "href");
                        String type = parser.getAttributeValue(null, "type");
                        if (href != null && !href.trim().isEmpty()) {
                            String cleanHref = href.trim();
                            boolean isAcq = rel != null && rel.startsWith("http://opds-spec.org/acquisition");
                            boolean isDownloadPath = cleanHref.contains("/download/");
                            if (isAcq || isDownloadPath) {
                                if (entryAcqHref == null) entryAcqHref = cleanHref;
                                if ((type != null && type.toLowerCase(Locale.US).contains("pdf"))
                                        || cleanHref.toLowerCase(Locale.US).endsWith(".pdf")) {
                                    entryPdfHref = cleanHref;
                                }
                            }
                        }
                    }
                } else if (event == XmlPullParser.TEXT && inEntry && inTitle) {
                    entryTitle.append(parser.getText());
                } else if (event == XmlPullParser.END_TAG) {
                    String tag = localTagName(parser.getName());
                    if ("title".equals(tag) && inTitle) {
                        inTitle = false;
                    } else if ("entry".equals(tag) && inEntry) {
                        inEntry = false;
                        String chosenHref = entryPdfHref != null ? entryPdfHref : entryAcqHref;
                        if (chosenHref != null) {
                            String normEntry = normalizeForMatch(entryTitle.toString());
                            String decodedHref = decodeHrefSafe(chosenHref).toLowerCase(Locale.US);
                            if (!normTitle.isEmpty() && normEntry.equals(normTitle)) {
                                exactTitleHref = chosenHref;
                            } else if (!normBookId.isEmpty()
                                    && (normEntry.equals(normBookId) || decodedHref.contains(normBookId))) {
                                if (exactIdHref == null) exactIdHref = chosenHref;
                            } else if (!normTitle.isEmpty()
                                    && ((!normEntry.isEmpty() && (normEntry.contains(normTitle) || normTitle.contains(normEntry)))
                                        || decodedHref.contains(normTitle))) {
                                if (partialHref == null) partialHref = chosenHref;
                            }
                        }
                    }
                }
                event = parser.next();
            }
        } catch (XmlPullParserException ex) {
            throw new IOException("Catálogo OPDS inválido.", ex);
        }
        if (exactTitleHref != null) return exactTitleHref;
        if (exactIdHref != null) return exactIdHref;
        return partialHref;
    }

    private boolean postQueueItemStatus(String hubUrl, String hubToken, String itemId, String status,
                                        boolean[] unauthorized) throws IOException {
        HttpURLConnection conn = null;
        try {
            String json = "{\"item_id\":\"" + escapeJson(itemId)
                + "\",\"status\":\"" + escapeJson(status) + "\"}";
            conn = openHubConnection(
                new URL(hubUrl + "/api/devices/" + DEVICE_ID + "/queue"),
                "POST", hubUrl, hubToken);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json");
            byte[] body = json.getBytes(StandardCharsets.UTF_8);
            try (OutputStream os = conn.getOutputStream()) {
                os.write(body);
            }
            int code = conn.getResponseCode();
            if (code == HttpURLConnection.HTTP_UNAUTHORIZED) {
                unauthorized[0] = true;
                return false;
            }
            if (code >= 200 && code < 300) {
                try (InputStream is = conn.getInputStream()) {
                    readResponseCapped(is, MAX_HTTP_RESPONSE_BYTES);
                } catch (IOException ignored) {
                    // Server accepted status update.
                }
                return true;
            }
            return false;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private void startReadingSession() {
        if (!isResumed || current == null || page == null) return;
        if (sessionStartMs > 0L && sessionBook != null
                && sessionBook.id().equals(current.id())
                && sessionPageIndex == pageIndex) {
            return;
        }
        if (sessionStartMs > 0L) flushReadingSession();
        sessionStartMs = System.currentTimeMillis();
        sessionBook = current;
        sessionPageIndex = pageIndex;
    }

    private void flushReadingSession() {
        if (sessionStartMs <= 0L || sessionBook == null) {
            sessionStartMs = 0L;
            sessionBook = null;
            return;
        }
        long nowMs = System.currentTimeMillis();
        long startSec = sessionStartMs / 1000L;
        long durationSec = (nowMs - sessionStartMs) / 1000L;
        Book book = sessionBook;
        int pageNum = Math.max(1, sessionPageIndex + 1);
        sessionStartMs = 0L;
        sessionBook = null;
        if (startSec <= 0L || durationSec <= 0L) return;
        if (durationSec > MAX_SINGLE_SESSION_SECONDS) durationSec = MAX_SINGLE_SESSION_SECONDS;

        synchronized (statsLock) {
            JSONArray events;
            try {
                events = new JSONArray(library.getString(PREF_PENDING_STATS_EVENTS, "[]"));
            } catch (JSONException ignored) {
                events = new JSONArray();
            }
            try {
                JSONObject ev = new JSONObject();
                ev.put("book_id", book.id());
                ev.put("title", book.title());
                ev.put("page", pageNum);
                ev.put("start_time", startSec);
                ev.put("duration", durationSec);
                events.put(ev);
            } catch (JSONException ignored) {
                return;
            }
            while (events.length() > MAX_PENDING_STATS_EVENTS) {
                events.remove(0);
            }
            String id = book.id();
            long totalSec = library.getLong("stats.read_sec." + id, 0L) + durationSec;
            int totalPages = library.getInt("stats.read_pages." + id, 0) + 1;
            library.edit()
                .putString(PREF_PENDING_STATS_EVENTS, events.toString())
                .putLong("stats.read_sec." + id, totalSec)
                .putInt("stats.read_pages." + id, totalPages)
                .putLong("stats.last_open." + id, nowMs / 1000L)
                .putBoolean("stats_dirty." + id, true)
                .apply();
        }
    }

    private boolean flushStatsToHub(String hubUrl, String hubToken, boolean[] unauthorized) throws IOException {
        JSONArray eventsSnapshot;
        Set<String> flushedEventKeys = new HashSet<>();
        JSONArray booksSnapshot = new JSONArray();
        Map<String, long[]> bookWatermarks = new HashMap<>();

        synchronized (statsLock) {
            try {
                eventsSnapshot = new JSONArray(library.getString(PREF_PENDING_STATS_EVENTS, "[]"));
            } catch (JSONException ignored) {
                eventsSnapshot = new JSONArray();
            }
            for (int i = 0; i < eventsSnapshot.length(); i++) {
                JSONObject ev = eventsSnapshot.optJSONObject(i);
                if (ev != null) flushedEventKeys.add(eventKey(ev));
            }
            for (Map.Entry<String, ?> entry : library.getAll().entrySet()) {
                String key = entry.getKey();
                if (!key.startsWith("stats_dirty.") || !Boolean.TRUE.equals(entry.getValue())) continue;
                String bookId = key.substring(12);
                int totalPages = Math.max(0, library.getInt("totalPages." + bookId, 0));
                int curPage = Math.max(1, library.getInt("page." + bookId, 0) + 1);
                double pct = totalPages > 0 ? Math.min(100.0, (curPage * 100.0) / totalPages) : 0.0;
                double roundedPct = Math.round(pct * 10.0) / 10.0;
                long readSec = Math.max(0L, library.getLong("stats.read_sec." + bookId, 0L));
                int readPages = Math.max(0, library.getInt("stats.read_pages." + bookId, 0));
                long lastOpen = Math.max(0L, library.getLong("stats.last_open." + bookId, 0L));
                String bookTitle = library.getString("name." + bookId, bookId);
                try {
                    JSONObject b = new JSONObject();
                    b.put("book_id", bookId);
                    b.put("title", bookTitle);
                    b.put("pages", totalPages);
                    b.put("current_page", curPage);
                    b.put("percent_finished", roundedPct);
                    b.put("total_read_time", readSec);
                    b.put("total_read_pages", readPages);
                    b.put("last_open", lastOpen);
                    booksSnapshot.put(b);
                    bookWatermarks.put(bookId, new long[] { readSec, lastOpen });
                } catch (JSONException ignored) {
                    // Skip malformed book entry.
                }
            }
        }

        if (eventsSnapshot.length() == 0 && booksSnapshot.length() == 0) return true;

        String payload;
        try {
            JSONObject root = new JSONObject();
            root.put("device_id", DEVICE_ID);
            root.put("platform", "android");
            root.put("books", booksSnapshot);
            root.put("page_events", eventsSnapshot);
            payload = root.toString();
        } catch (JSONException ex) {
            return false;
        }

        HttpURLConnection conn = null;
        try {
            conn = openHubConnection(new URL(hubUrl + "/api/sync/stats"), "POST", hubUrl, hubToken);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json");
            byte[] body = payload.getBytes(StandardCharsets.UTF_8);
            try (OutputStream os = conn.getOutputStream()) {
                os.write(body);
            }
            int code = conn.getResponseCode();
            if (code == HttpURLConnection.HTTP_UNAUTHORIZED) {
                unauthorized[0] = true;
                return false;
            }
            if (code >= 200 && code < 300) {
                try (InputStream is = conn.getInputStream()) {
                    readResponseCapped(is, MAX_HTTP_RESPONSE_BYTES);
                } catch (IOException ignored) {
                    // Server accepted stats payload.
                }
                synchronized (statsLock) {
                    JSONArray currentEvents;
                    try {
                        currentEvents = new JSONArray(library.getString(PREF_PENDING_STATS_EVENTS, "[]"));
                    } catch (JSONException ignored) {
                        currentEvents = new JSONArray();
                    }
                    JSONArray remaining = new JSONArray();
                    for (int i = 0; i < currentEvents.length(); i++) {
                        JSONObject ev = currentEvents.optJSONObject(i);
                        if (ev != null && !flushedEventKeys.contains(eventKey(ev))) {
                            remaining.put(ev);
                        }
                    }
                    SharedPreferences.Editor editor = library.edit();
                    if (remaining.length() == 0) {
                        editor.remove(PREF_PENDING_STATS_EVENTS);
                    } else {
                        editor.putString(PREF_PENDING_STATS_EVENTS, remaining.toString());
                    }
                    for (Map.Entry<String, long[]> wm : bookWatermarks.entrySet()) {
                        String id = wm.getKey();
                        long[] mark = wm.getValue();
                        long curSec = library.getLong("stats.read_sec." + id, 0L);
                        long curOpen = library.getLong("stats.last_open." + id, 0L);
                        if (curSec <= mark[0] && curOpen <= mark[1]) {
                            editor.putBoolean("stats_dirty." + id, false);
                        }
                    }
                    editor.apply();
                }
                return true;
            }
            return false;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private static String eventKey(JSONObject ev) {
        return ev.optString("book_id", "") + "|"
            + ev.optInt("page", 0) + "|"
            + ev.optLong("start_time", 0L) + "|"
            + ev.optLong("duration", 0L);
    }

    private static boolean isValidHubToken(String token) {
        if (token == null || token.isEmpty() || token.length() > 256) return false;
        for (int i = 0; i < token.length(); i++) {
            char c = token.charAt(i);
            if (c < 0x21 || c > 0x7e) return false;
        }
        return true;
    }

    private static int effectivePort(URL url) {
        int port = url.getPort();
        return port != -1 ? port : url.getDefaultPort();
    }

    private static boolean isSameOrigin(URL target, String hubUrl) {
        if (target == null || hubUrl == null || hubUrl.isEmpty()) return false;
        try {
            URL hub = new URL(hubUrl);
            String targetProto = target.getProtocol();
            String hubProto = hub.getProtocol();
            String targetHost = target.getHost();
            String hubHost = hub.getHost();
            if (targetProto == null || hubProto == null || targetHost == null || hubHost == null) {
                return false;
            }
            return targetProto.equalsIgnoreCase(hubProto)
                && targetHost.equalsIgnoreCase(hubHost)
                && effectivePort(target) == effectivePort(hub);
        } catch (IOException ignored) {
            return false;
        }
    }

    private static boolean isRedirectStatus(int code) {
        return code == HttpURLConnection.HTTP_MOVED_PERM
            || code == HttpURLConnection.HTTP_MOVED_TEMP
            || code == HttpURLConnection.HTTP_SEE_OTHER
            || code == 307
            || code == 308;
    }

    private HttpURLConnection openHubConnection(URL url, String method, String hubUrl, String token)
            throws IOException {
        HttpURLConnection conn = (HttpURLConnection) url.openConnection();
        conn.setRequestMethod(method);
        conn.setConnectTimeout(HTTP_CONNECT_TIMEOUT_MS);
        conn.setReadTimeout(HTTP_READ_TIMEOUT_MS);
        conn.setInstanceFollowRedirects(false);
        if (token != null && !token.isEmpty() && isValidHubToken(token) && isSameOrigin(url, hubUrl)) {
            conn.setRequestProperty("Authorization", "Bearer " + token);
        }
        return conn;
    }

    private void notifyUnauthorized() {
        runOnUiThread(() -> toast("Token de hub requerido o inválido."));
    }

    private static URL resolveAllowedHttpUrl(String hubUrl, String rawUrl) throws IOException {
        URL base = new URL(hubUrl.endsWith("/") ? hubUrl : hubUrl + "/");
        URL resolved = new URL(base, rawUrl.trim());
        String protocol = resolved.getProtocol() != null
            ? resolved.getProtocol().toLowerCase(Locale.US) : "";
        if (!"http".equals(protocol) && !"https".equals(protocol)) {
            throw new IOException("Esquema de URL no permitido: " + protocol);
        }
        return resolved;
    }

    private static String sanitizeBookId(String raw) {
        if (raw == null) return "";
        String cleaned = raw.trim().replaceAll("[^A-Za-z0-9._-]+", "-");
        while (cleaned.contains("..")) cleaned = cleaned.replace("..", ".");
        cleaned = cleaned.replaceAll("^[._-]+|[._-]+$", "");
        if (cleaned.length() > 120) {
            cleaned = cleaned.substring(0, 120).replaceAll("[._-]+$", "");
        }
        return cleaned;
    }

    private static String localTagName(String rawName) {
        if (rawName == null) return "";
        int colon = rawName.indexOf(':');
        return (colon >= 0 ? rawName.substring(colon + 1) : rawName).toLowerCase(Locale.US);
    }

    private static String normalizeForMatch(String raw) {
        if (raw == null) return "";
        return raw.trim().replaceAll("\\s+", " ").toLowerCase(Locale.US);
    }

    private static String decodeHrefSafe(String href) {
        try {
            return URLDecoder.decode(href, StandardCharsets.UTF_8);
        } catch (IllegalArgumentException ignored) {
            return href;
        }
    }

    private static String readResponseCapped(InputStream is, int maxBytes) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[4096];
        int total = 0;
        int n;
        while ((n = is.read(buf)) != -1) {
            if (total + n > maxBytes) {
                throw new IOException("Respuesta HTTP excede el límite permitido.");
            }
            out.write(buf, 0, n);
            total += n;
        }
        return out.toString(StandardCharsets.UTF_8);
    }

    private static long parseUpdatedAtEpochSeconds(String raw) {
        if (raw == null) return 0L;
        String trimmed = raw.trim();
        if (trimmed.isEmpty()) return 0L;
        try {
            return OffsetDateTime.parse(trimmed).toEpochSecond();
        } catch (DateTimeParseException ignored) {}
        try {
            return Instant.parse(trimmed).getEpochSecond();
        } catch (DateTimeParseException ignored) {}
        try {
            double val = Double.parseDouble(trimmed);
            long epoch = (long) val;
            return epoch > 1_000_000_000_000L ? epoch / 1000L : Math.max(0L, epoch);
        } catch (NumberFormatException ignored) {}
        return 0L;
    }

    private static String escapeJson(String raw) {
        if (raw == null) return "";
        StringBuilder sb = new StringBuilder(raw.length() + 16);
        for (int i = 0; i < raw.length(); i++) {
            char c = raw.charAt(i);
            switch (c) {
                case '\\' -> sb.append("\\\\");
                case '"' -> sb.append("\\\"");
                case '\n' -> sb.append("\\n");
                case '\r' -> sb.append("\\r");
                case '\t' -> sb.append("\\t");
                default -> {
                    if (c < 0x20) {
                        sb.append(String.format(Locale.US, "\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
                }
            }
        }
        return sb.toString();
    }

    private void toast(String text) {
        if (!isDestroyed()) Toast.makeText(this, text, Toast.LENGTH_LONG).show();
    }

    @Override protected void onResume() {
        super.onResume();
        isResumed = true;
        startReadingSession();
    }

    @Override protected void onPause() {
        flushReadingSession();
        isResumed = false;
        super.onPause();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        state.putBoolean("textMode", textMode);
        state.putBoolean("fitWidth", fitWidth);
        super.onSaveInstanceState(state);
    }

    @Override protected void onDestroy() {
        flushReadingSession();
        revision++;
        pause();
        if (voice != null) voice.shutdown();
        worker.shutdownNow();
        super.onDestroy();
    }
}
