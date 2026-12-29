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

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import android.widget.EditText;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public final class ReaderActivity extends Activity {
    private static final int BG = 0xff0e0e10;
    private static final int PANEL = 0xff19191d;
    private static final int LINE = 0xff29292f;
    private static final int INK = 0xffe6e6e9;
    private static final int MUTED = 0xffaaaab4;
    private static final int ACCENT = 0xffffd60a;
    private static final int PICK_PDF = 1;
    private static final String PREF_HUB_URL = "lumbre_hub_url";
    private static final String DEVICE_ID = "tablet";

    private final ExecutorService worker = Executors.newSingleThreadExecutor();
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
        ParcelFileDescriptor descriptor = ParcelFileDescriptor.open(file(book), ParcelFileDescriptor.MODE_READ_ONLY);
        try {
            return new PdfRenderer(descriptor);
        } catch (IOException | RuntimeException error) {
            descriptor.close();
            throw error;
        }
    }

    private void open(Book book) {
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
                        savePosition();
                        updateControls();
                        showPage();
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
        pause();
        pageIndex = index;
        passageIndex = 0;
        loadPage();
    }

    private void savePosition() {
        library.edit().putInt("page." + current.id(), pageIndex)
            .putInt("passage." + current.id(), passageIndex).apply();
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
        String saved = library.getString(PREF_HUB_URL, "");
        EditText input = new EditText(this);
        input.setHint("http://192.168.0.10:8788");
        input.setText(saved);
        new AlertDialog.Builder(this)
            .setTitle("Sincronizar con Hub Lumbre")
            .setView(input)
            .setPositiveButton("Sincronizar", (d, w) -> {
                String url = input.getText().toString().trim();
                if (!url.startsWith("http://") && !url.startsWith("https://")) {
                    toast("Ingresá una URL http:// válida.");
                    return;
                }
                while (url.endsWith("/")) url = url.substring(0, url.length() - 1);
                library.edit().putString(PREF_HUB_URL, url).apply();
                final String hub = url;
                if (current != null && page != null) {
                    syncStateToHub(hub, current.id(), pageIndex + 1, page.count());
                }
                pullHubQueue(hub);
            })
            .setNegativeButton("Cancelar", null)
            .show();
    }

    private void syncStateToHub(String hubUrl, String bookId, int pageNum, int totalPages) {
        worker.execute(() -> {
            HttpURLConnection conn = null;
            try {
                double pct = totalPages > 0 ? Math.min(100.0, (pageNum * 100.0) / totalPages) : 0.0;
                String json = "{\"book_id\":\"" + escapeJson(bookId)
                    + "\",\"device_id\":\"" + DEVICE_ID
                    + "\",\"position\":" + passageIndex
                    + ",\"page\":" + pageNum
                    + ",\"percent\":" + String.format(Locale.US, "%.1f", pct) + "}";
                conn = (HttpURLConnection) new URL(hubUrl + "/api/sync/state").openConnection();
                conn.setRequestMethod("POST");
                conn.setConnectTimeout(5000);
                conn.setReadTimeout(8000);
                conn.setDoOutput(true);
                conn.setRequestProperty("Content-Type", "application/json");
                byte[] body = json.getBytes(StandardCharsets.UTF_8);
                try (OutputStream os = conn.getOutputStream()) {
                    os.write(body);
                }
                int code = conn.getResponseCode();
                if (code >= 200 && code < 300) {
                    runOnUiThread(() -> toast("Progreso sincronizado con el hub."));
                } else {
                    runOnUiThread(() -> toast("Hub respondió HTTP " + code));
                }
            } catch (IOException ex) {
                runOnUiThread(() -> toast("Sin conexión con el hub (modo offline)."));
            } finally {
                if (conn != null) conn.disconnect();
            }
        });
    }

    private void pullHubQueue(String hubUrl) {
        worker.execute(() -> {
            HttpURLConnection conn = null;
            try {
                conn = (HttpURLConnection) new URL(hubUrl + "/api/devices/" + DEVICE_ID + "/queue?status=pending").openConnection();
                conn.setRequestMethod("GET");
                conn.setConnectTimeout(5000);
                conn.setReadTimeout(8000);
                int code = conn.getResponseCode();
                if (code >= 200 && code < 300) {
                    ByteArrayOutputStream out = new ByteArrayOutputStream();
                    try (InputStream is = conn.getInputStream()) {
                        byte[] buf = new byte[2048];
                        int n;
                        while ((n = is.read(buf)) > 0) out.write(buf, 0, n);
                    }
                    String text = out.toString(StandardCharsets.UTF_8);
                    boolean hasPending = text.contains("\"pending\"");
                    runOnUiThread(() -> toast(hasPending
                        ? "Hay libros pendientes en la cola del hub."
                        : "Cola al día: sin libros pendientes."));
                }
            } catch (IOException ex) {
                // Offline-first: ignore silently when hub is unreachable
            } finally {
                if (conn != null) conn.disconnect();
            }
        });
    }

    private static String escapeJson(String raw) {
        return raw == null ? "" : raw.replace("\\", "\\\\").replace("\"", "\\\"");
    }

    private void toast(String text) {
        if (!isDestroyed()) Toast.makeText(this, text, Toast.LENGTH_LONG).show();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        state.putBoolean("textMode", textMode);
        state.putBoolean("fitWidth", fitWidth);
        super.onSaveInstanceState(state);
    }

    @Override protected void onDestroy() {
        revision++;
        pause();
        if (voice != null) voice.shutdown();
        worker.shutdownNow();
        super.onDestroy();
    }
}
