import QtQuick
import QtQuick.Controls
import QtQuick.Controls.Material
import QtQuick.Layouts
import QtMultimedia

ApplicationWindow {
    id: win
    width: 920
    height: 660
    minimumWidth: 560
    minimumHeight: 420
    visible: true
    title: backend.title.length > 0 ? backend.title : qsTr("Lux")
    color: theme.background
    onWidthChanged: refreshHighlightGeometry()
    onHeightChanged: refreshHighlightGeometry()

    Material.theme: theme.light ? Material.Light : Material.Dark
    Material.accent: theme.accent
    Material.background: theme.background
    Material.foreground: theme.foreground

    property bool focusMode: false
    property bool focusTopPeek: false
    property bool focusBottomPeek: false
    property bool focusRightPeek: false
    onFocusModeChanged: {
        if (!focusMode) {
            focusTopPeek = false;
            focusBottomPeek = false;
            focusRightPeek = false;
            focusTopHideTimer.stop();
            focusBottomHideTimer.stop();
            focusRightHideTimer.stop();
        }
    }
    property bool visualMode: false
    property int visualAnchor: 0
    property int visualEnd: 0
    property bool vimCommandOpen: false
    property bool vimGPending: false
    property int searchHitIndex: -1
    property int vimWordAnchor: -1
    property int vimWordCursor: -1
    property bool studyOpen: false
    property int studyTab: 0
    property string notesFilter: "all"
    property string selectedNoteColor: "yellow"
    property string editingNoteId: ""
    property string editingNoteText: ""
    property string editingNoteColor: "yellow"
    property string lastCreatedAnnotationId: ""
    property var knownAnnotationIds: []
    property bool annotationPopoverOpen: false
    property bool popoverConfirmDelete: false
    property string popoverAnnotationId: ""
    property string popoverNoteText: ""
    property string popoverColor: "yellow"
    property real popoverAnchorX: 0
    property real popoverAnchorY: 0
    property var highlightStripsModel: []
    property bool selectionBarOpen: false
    property bool selectionNoteMode: false
    property string selectionQuote: ""
    property int selectionPage: 1
    property string selectionRectJson: ""
    property real selectionAnchorX: 0
    property real selectionAnchorY: 0
    property var pdfSelectedRects: []
    property var pdfSelectedNormRects: []
    property int pdfSelectedPage: 0
    property Item priorFocusItem: null
    property bool commandStealsFocus: false
    property var commandCache: []
    property bool barControlsAvailable: false
    onStudyOpenChanged: {
        win.refreshHighlightGeometry();
        if (!studyOpen) {
            win.editingNoteId = "";
            view.forceActiveFocus();
        }
    }
    readonly property bool editingText: question.activeFocus
                                        || win.vimCommandOpen
                                        || vimCommandInput.activeFocus
                                        || ((win.studyOpen || win.focusRightPeek) && (searchInput.activeFocus
                                                                                      || noteInput.activeFocus
                                                                                      || memoryInput.activeFocus
                                                                                      || win.editingNoteId.length > 0))
                                        || selectionNoteInput.activeFocus
                                        || popoverNoteInput.activeFocus
                                        || goToPageDialog.opened
                                        || commandPaletteDialog.opened || libraryDialog.opened
    readonly property bool readerShortcuts: backend.size > 0 && !editingText
                                            && !settingsDialog.opened && !help.opened

    readonly property bool pdfNavigationEnabled: readerShortcuts && view.showingPdf

    component IconButton: ToolButton {
        required property string glyph
        property bool followed: false
        display: AbstractButton.IconOnly
        icon.source: "qrc:/icons/" + glyph + ".svg"
        icon.width: 22
        icon.height: 22
        Layout.preferredWidth: 44
        Layout.minimumWidth: 44
        Layout.preferredHeight: 44
        Material.roundedScale: theme.radius
        focusPolicy: Qt.TabFocus
        Accessible.name: text
        ToolTip.visible: hovered && text.length > 0
        ToolTip.delay: 200
        ToolTip.text: text
        background: Rectangle {
            radius: theme.radius
            color: followed ? theme.accent : "transparent"
            opacity: down ? 0.75 : 1
            border.width: 0
        }
    }

    function visualRangeStart() {
        return Math.min(win.visualAnchor, win.visualEnd);
    }

    function visualRangeEnd() {
        return Math.max(win.visualAnchor, win.visualEnd);
    }

    function visualSnippet(text, fromEnd, maxLen) {
        const clean = (text || "").replace(/\s+/g, " ").trim();
        if (!clean.length)
            return "";
        if (clean.length <= maxLen)
            return clean;
        if (fromEnd)
            return "…" + clean.slice(clean.length - (maxLen - 1)).trim();
        return clean.slice(0, maxLen - 1).trim() + "…";
    }

    function visualPreviewText() {
        if (backend.size <= 0)
            return "";
        const start = win.visualRangeStart();
        const end = win.visualRangeEnd();
        const count = end - start + 1;
        if (start === end) {
            const single = win.visualSnippet(backend.rangeText(start, start), false, 48);
            if (!single.length)
                return qsTr("1 fragmento");
            return qsTr("1 fragmento · «%1»").arg(single);
        }
        const first = win.visualSnippet(backend.rangeText(start, start), false, 28);
        const last = win.visualSnippet(backend.rangeText(end, end), true, 28);
        if (!first.length && !last.length)
            return qsTr("%1 fragmentos").arg(count);
        return qsTr("%1 fragmentos · «%2» → «%3»").arg(count).arg(first).arg(last);
    }

    function vimModeLabel() {
        if (win.vimCommandOpen)
            return ":COMANDO";
        if (win.visualMode)
            return "VISUAL";
        return "NORMAL";
    }

    function openVimCommandBar() {
        win.vimCommandOpen = true;
        vimCommandInput.text = "";
        vimCommandInput.forceActiveFocus();
    }

    function closeVimCommandBar(restoreFocus) {
        win.vimCommandOpen = false;
        vimCommandInput.text = "";
        if (restoreFocus)
            view.forceActiveFocus();
    }

    function executeVimCommand(raw) {
        const cmd = String(raw || "").trim().replace(/^:+/, "");
        if (!cmd.length) {
            win.closeVimCommandBar(true);
            return;
        }
        if (cmd === "w") {
            backend.triggerSync();
            win.closeVimCommandBar(true);
            return;
        }
        if (cmd === "q") {
            win.closeVimCommandBar(false);
            if (win.annotationPopoverOpen) win.closeAnnotationPopover();
            else if (win.selectionBarOpen) win.closeSelectionBar(true);
            else if (win.visualMode) win.visualMode = false;
            else if (help.opened) help.close();
            else if (settingsDialog.opened) settingsDialog.close();
            else if (commandPaletteDialog.opened) commandPaletteDialog.close();
            else if (goToPageDialog.opened) goToPageDialog.close();
            else if (libraryDialog.opened) libraryDialog.close();
            else if (win.studyOpen) win.studyOpen = false;
            else Qt.quit();
            return;
        }
        if (cmd === "wq" || cmd === "x") {
            backend.triggerSync();
            win.closeVimCommandBar(false);
            vimQuitTimer.restart();
            return;
        }
        const pageNum = parseInt(cmd, 10);
        if (/^\d+$/.test(cmd) && !isNaN(pageNum) && pageNum >= 1) {
            backend.goToPage(Math.min(Math.max(1, backend.pages), pageNum));
            win.closeVimCommandBar(true);
            return;
        }
        win.closeVimCommandBar(true);
    }

    function stepSearchResult(delta) {
        const results = backend.searchResults || [];
        if (results.length === 0)
            return;
        const count = results.length;
        let next = win.searchHitIndex;
        if (next < 0)
            next = delta > 0 ? 0 : count - 1;
        else
            next = (next + delta + count) % count;
        win.searchHitIndex = next;
        const hit = results[next];
        if (!hit)
            return;
        const targetBook = hit.book_id || "";
        const fragIdx = hit.fragment_idx !== undefined ? hit.fragment_idx : -1;
        const targetPg = hit.page !== undefined ? hit.page : -1;
        if (backend.searchAllBooks && targetBook.length > 0 && targetBook !== backend.bookId)
            backend.openBookAt(targetBook, fragIdx, targetPg);
        else if (fragIdx >= 0)
            backend.seek(fragIdx);
        else if (targetPg > 0)
            backend.goToPage(targetPg);
    }

    function deoverlapLineStrips(strips, minSize) {
        if (!strips || strips.length <= 1)
            return strips || [];
        const minDim = minSize !== undefined ? minSize : 0.002;
        const sorted = strips.slice().sort(function(a, b) {
            return (a.y - b.y) || (a.x - b.x);
        });
        for (let i = 0; i < sorted.length - 1; ++i) {
            const cur = sorted[i];
            const next = sorted[i + 1];
            if (!cur || !next)
                continue;
            const useHeight = cur.height !== undefined;
            const curDim = useHeight ? cur.height : cur.h;
            const nextDim = useHeight ? next.height : next.h;
            const curEnd = cur.y + curDim;
            if (next.y < curEnd) {
                const nextEnd = next.y + nextDim;
                const mid = (curEnd + next.y) * 0.5;
                if (useHeight) {
                    cur.height = Math.max(minDim, mid - cur.y);
                    next.y = mid;
                    next.height = Math.max(minDim, nextEnd - mid);
                } else {
                    cur.h = Math.max(minDim, mid - cur.y);
                    next.y = mid;
                    next.h = Math.max(minDim, nextEnd - mid);
                }
            }
        }
        return sorted;
    }

    function currentPdfWordsPage() {
        return (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
    }

    function normalizedPdfWord(w, lw, lh) {
        const lineVal = w.line !== undefined ? Number(w.line) : -1;
        const blockVal = w.block !== undefined ? Number(w.block) : -1;
        if (w.w !== undefined && w.h !== undefined) {
            const x0 = Math.max(0, Math.min(1, Number(w.x || 0)));
            const y0 = Math.max(0, Math.min(1, Number(w.y || 0)));
            return {
                x0: x0,
                y0: y0,
                x1: Math.max(x0, Math.min(1, x0 + Number(w.w || 0))),
                y1: Math.max(y0, Math.min(1, y0 + Number(w.h || 0))),
                line: lineVal,
                block: blockVal,
                text: String(w.text || "")
            };
        }
        const divW = lw > 0 ? lw : 1;
        const divH = lh > 0 ? lh : 1;
        const x0 = (w.xMin !== undefined ? Number(w.xMin) : Number(w.x || 0)) / divW;
        const y0 = (w.yMin !== undefined ? Number(w.yMin) : Number(w.y || 0)) / divH;
        const x1 = (w.xMax !== undefined ? Number(w.xMax) : (Number(w.x || 0) + Number(w.width || 0))) / divW;
        const y1 = (w.yMax !== undefined ? Number(w.yMax) : (Number(w.y || 0) + Number(w.height || 0))) / divH;
        return { x0: x0, y0: y0, x1: x1, y1: y1, line: lineVal, block: blockVal, text: String(w.text || "") };
    }

    function uncropNormRect(r, cb) {
        if (!cb || !(Number(cb.w) > 0) || !(Number(cb.h) > 0))
            return { x: Number(r.x || 0), y: Number(r.y || 0), w: Number(r.w || 0), h: Number(r.h || 0) };
        const cx = Number(cb.x || 0);
        const cy = Number(cb.y || 0);
        const cw = Number(cb.w);
        const ch = Number(cb.h);
        return {
            x: cx + Number(r.x || 0) * cw,
            y: cy + Number(r.y || 0) * ch,
            w: Number(r.w || 0) * cw,
            h: Number(r.h || 0) * ch
        };
    }

    function cropNormRect(r, cb) {
        if (!cb || !(Number(cb.w) > 0) || !(Number(cb.h) > 0))
            return { x: Number(r.x || 0), y: Number(r.y || 0), w: Number(r.w || 0), h: Number(r.h || 0) };
        const cx = Number(cb.x || 0);
        const cy = Number(cb.y || 0);
        const cw = Number(cb.w);
        const ch = Number(cb.h);
        const rx = Number(r.x || 0);
        const ry = Number(r.y || 0);
        const rw = Number(r.w || 0);
        const rh = Number(r.h || 0);
        const x0 = Math.max(0, Math.min(1, (rx - cx) / cw));
        const y0 = Math.max(0, Math.min(1, (ry - cy) / ch));
        const x1 = Math.max(x0, Math.min(1, (rx + rw - cx) / cw));
        const y1 = Math.max(y0, Math.min(1, (ry + rh - cy) / ch));
        return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
    }

    function updateVimWordSelection() {
        if (!view.showingPdf || win.vimWordAnchor < 0 || win.vimWordCursor < 0)
            return;
        const pg = win.currentPdfWordsPage();
        const layout = backend.pageWordsFor(pg);
        const words = (layout && layout.words) ? layout.words : [];
        if (!words.length)
            return;
        const lw = (layout && layout.width > 0) ? Number(layout.width) : 0;
        const lh = (layout && layout.height > 0) ? Number(layout.height) : 0;
        const lo = Math.max(0, Math.min(words.length - 1, Math.min(win.vimWordAnchor, win.vimWordCursor)));
        const hi = Math.max(0, Math.min(words.length - 1, Math.max(win.vimWordAnchor, win.vimWordCursor)));
        const tokens = [];
        const lineRects = [];
        let unionX0 = 1e9, unionY0 = 1e9, unionX1 = -1e9, unionY1 = -1e9;
        let curLine = null;
        for (let i = lo; i <= hi; ++i) {
            const w = win.normalizedPdfWord(words[i], lw, lh);
            if (w.text.length > 0)
                tokens.push(w.text);
            unionX0 = Math.min(unionX0, w.x0);
            unionY0 = Math.min(unionY0, w.y0);
            unionX1 = Math.max(unionX1, w.x1);
            unionY1 = Math.max(unionY1, w.y1);
            const cy = (w.y0 + w.y1) * 0.5;
            let sameLine = false;
            if (curLine && w.x0 >= curLine.x0 - 0.02) {
                if (w.block >= 0 && curLine.block >= 0 && w.block !== curLine.block)
                    sameLine = false;
                else if (w.line >= 0 && curLine.line >= 0)
                    sameLine = (w.line === curLine.line);
                else
                    sameLine = Math.abs(cy - curLine.cy) < Math.max(0.014, (w.y1 - w.y0) * 0.75);
            }
            if (sameLine) {
                curLine.x0 = Math.min(curLine.x0, w.x0);
                curLine.y0 = Math.min(curLine.y0, w.y0);
                curLine.x1 = Math.max(curLine.x1, w.x1);
                curLine.y1 = Math.max(curLine.y1, w.y1);
                curLine.cy = (curLine.y0 + curLine.y1) * 0.5;
            } else {
                curLine = { x0: w.x0, y0: w.y0, x1: w.x1, y1: w.y1, cy: cy, line: w.line, block: w.block };
                lineRects.push(curLine);
            }
        }
        let normRects = [];
        for (let i = 0; i < lineRects.length; ++i) {
            const lr = lineRects[i];
            normRects.push({
                x: lr.x0,
                y: lr.y0,
                w: Math.max(0.002, lr.x1 - lr.x0),
                h: Math.max(0.002, lr.y1 - lr.y0)
            });
        }
        normRects = win.deoverlapLineStrips(normRects, 0.002);
        const pw = pageImage.paintedWidth > 0 ? pageImage.paintedWidth : pageImage.width;
        const ph = pageImage.paintedHeight > 0 ? pageImage.paintedHeight : pageImage.height;
        const padX = pageImage.x + (pageImage.width - pw) * 0.5;
        const padY = pageImage.y;
        const scaledRects = [];
        for (let i = 0; i < normRects.length; ++i) {
            const nr = normRects[i];
            scaledRects.push({
                x: padX + nr.x * pw,
                y: padY + nr.y * ph,
                width: Math.max(2, nr.w * pw),
                height: Math.max(2, nr.h * ph)
            });
        }
        const imgW = (layout.imageSize && layout.imageSize.width > 0) ? Number(layout.imageSize.width)
                   : (pageImage.sourceSize.width > 0 ? Number(pageImage.sourceSize.width) : pw);
        const imgH = (layout.imageSize && layout.imageSize.height > 0) ? Number(layout.imageSize.height)
                   : (pageImage.sourceSize.height > 0 ? Number(pageImage.sourceSize.height) : ph);
        const cb = (layout && layout.cropBox && Number(layout.cropBox.w) > 0 && Number(layout.cropBox.h) > 0)
            ? layout.cropBox : null;
        const savedNormRects = cb
            ? normRects.map(function(nr) { return win.uncropNormRect(nr, cb); })
            : normRects;
        const savedUnion = cb
            ? win.uncropNormRect({ x: unionX0, y: unionY0, w: unionX1 - unionX0, h: unionY1 - unionY0 }, cb)
            : { x: unionX0, y: unionY0, w: unionX1 - unionX0, h: unionY1 - unionY0 };
        const rectObj = {
            locatable: true,
            x: savedUnion.x * imgW,
            y: savedUnion.y * imgH,
            width: Math.max(1, savedUnion.w * imgW),
            height: Math.max(1, savedUnion.h * imgH),
            imageWidth: imgW,
            imageHeight: imgH,
            normRects: savedNormRects
        };
        win.pdfSelectedPage = pg;
        win.pdfSelectedRects = scaledRects;
        win.pdfSelectedNormRects = normRects;
        win.selectionPage = pg;
        win.selectionQuote = tokens.join(" ").replace(/\s+/g, " ").trim();
        win.selectionRectJson = JSON.stringify(rectObj);
    }

    function moveVimVisualCursor(motion) {
        if (!win.visualMode || backend.size <= 0)
            return;
        if (!view.showingPdf) {
            if (motion === "h" || motion === "b" || motion === "0")
                win.extendVisualSelection(-1);
            else
                win.extendVisualSelection(1);
            return;
        }
        const pg = win.currentPdfWordsPage();
        const layout = backend.pageWordsFor(pg);
        const words = (layout && layout.words) ? layout.words : [];
        if (!words.length) {
            if (motion === "h" || motion === "b" || motion === "0")
                win.extendVisualSelection(-1);
            else
                win.extendVisualSelection(1);
            return;
        }
        const lw = (layout && layout.width > 0) ? Number(layout.width) : 0;
        const lh = (layout && layout.height > 0) ? Number(layout.height) : 0;
        if (win.vimWordAnchor < 0) win.vimWordAnchor = 0;
        if (win.vimWordCursor < 0) win.vimWordCursor = win.vimWordAnchor;
        let idx = Math.max(0, Math.min(words.length - 1, win.vimWordCursor));
        if (motion === "h" || motion === "b") {
            idx = Math.max(0, idx - 1);
        } else if (motion === "l" || motion === "w" || motion === "e") {
            idx = Math.min(words.length - 1, idx + 1);
        } else if (motion === "0" || motion === "$") {
            const cur = win.normalizedPdfWord(words[idx], lw, lh);
            const curCy = (cur.y0 + cur.y1) * 0.5;
            const tol = Math.max(0.014, (cur.y1 - cur.y0) * 0.75);
            const step = motion === "0" ? -1 : 1;
            while (idx + step >= 0 && idx + step < words.length) {
                const cand = win.normalizedPdfWord(words[idx + step], lw, lh);
                const same = (cur.block >= 0 && cand.block >= 0 && cur.block !== cand.block)
                    ? false
                    : ((cur.line >= 0 && cand.line >= 0) ? (cur.line === cand.line)
                       : (Math.abs(((cand.y0 + cand.y1) * 0.5) - curCy) < tol));
                if (!same)
                    break;
                idx += step;
            }
        }
        win.vimWordCursor = idx;
        win.updateVimWordSelection();
        const pw = pageImage.paintedWidth > 0 ? pageImage.paintedWidth : pageImage.width;
        const ph = pageImage.paintedHeight > 0 ? pageImage.paintedHeight : pageImage.height;
        const w = win.normalizedPdfWord(words[idx], lw, lh);
        const wordY = view.pageMargin + pageImage.y + w.y0 * ph;
        if (wordY < view.contentY + 24)
            view.smoothScrollTo(Math.max(0, wordY - 40));
        else if (wordY + (w.y1 - w.y0) * ph > view.contentY + view.height - 40)
            view.smoothScrollTo(Math.max(0, wordY - Math.round(view.height * 0.6)));
    }

    function toggleVisualMode() {
        if (backend.size <= 0)
            return;
        if (win.visualMode) {
            win.visualMode = false;
            win.vimWordAnchor = -1;
            win.vimWordCursor = -1;
            if (!view.showingPdf && fragment.selectedText.length > 0)
                fragment.deselect();
        } else {
            win.visualMode = true;
            win.visualAnchor = backend.position;
            win.visualEnd = backend.position;
            const pg = win.currentPdfWordsPage();
            const layout = view.showingPdf ? backend.pageWordsFor(pg) : null;
            if (layout && layout.words && layout.words.length > 0) {
                const lw = (layout && layout.width > 0) ? Number(layout.width) : 0;
                const lh = (layout && layout.height > 0) ? Number(layout.height) : 0;
                const ph = pageImage.paintedHeight > 0 ? pageImage.paintedHeight : pageImage.height;
                let startWord = 0;
                for (let i = 0; i < layout.words.length; ++i) {
                    const nw = win.normalizedPdfWord(layout.words[i], lw, lh);
                    if (nw.y0 * ph + view.pageMargin + pageImage.y >= view.contentY + 12) {
                        startWord = i;
                        break;
                    }
                }
                win.vimWordAnchor = startWord;
                win.vimWordCursor = startWord;
                win.updateVimWordSelection();
            } else {
                win.vimWordAnchor = -1;
                win.vimWordCursor = -1;
                if (!view.showingPdf && backend.activeFragmentStart >= 0 && backend.activeFragmentEnd > backend.activeFragmentStart) {
                    fragment.select(Math.max(0, backend.activeFragmentStart),
                                    Math.min(fragment.length, backend.activeFragmentEnd));
                }
            }
        }
        if (commandPaletteDialog.opened)
            win.rebuildCommandCache();
    }

    function extendVisualSelection(delta) {
        if (!win.visualMode || backend.size <= 0)
            return;
        win.visualEnd = Math.max(0, Math.min(backend.size - 1, win.visualEnd + delta));
        if (!view.showingPdf && fragment.length > 0) {
            const snippet = backend.rangeText(win.visualRangeStart(), win.visualRangeEnd()).trim();
            if (snippet.length > 0) {
                const plain = fragment.getText(0, fragment.length);
                const idx = plain.indexOf(snippet.slice(0, Math.min(snippet.length, 48)));
                if (idx >= 0) {
                    const endIdx = Math.min(fragment.length, idx + snippet.length);
                    fragment.select(idx, endIdx);
                }
            }
        }
    }

    function commitVisualHighlightWithColor(color) {
        if (!win.visualMode || backend.size <= 0)
            return;
        const safeColor = color || win.selectedNoteColor || "yellow";
        win.selectedNoteColor = safeColor;
        if (win.pdfSelectedNormRects && win.pdfSelectedNormRects.length > 0 && win.selectionQuote.length > 0) {
            backend.addAnnotationQuote(win.selectionQuote, "", safeColor, win.selectionPage, win.selectionRectJson);
            win.pdfSelectedRects = [];
            win.pdfSelectedNormRects = [];
            win.pdfSelectedPage = 0;
            win.selectionQuote = "";
            win.selectionRectJson = "";
        } else {
            backend.addAnnotationRange(win.visualRangeStart(), win.visualRangeEnd(), "", safeColor);
        }
        win.visualMode = false;
        win.vimWordAnchor = -1;
        win.vimWordCursor = -1;
        if (commandPaletteDialog.opened)
            win.rebuildCommandCache();
    }

    function commitVisualHighlight() {
        win.commitVisualHighlightWithColor(win.selectedNoteColor || "yellow");
    }

    function openSelectionBarForVisual(noteMode) {
        if (!win.visualMode || backend.size <= 0)
            return;
        if (!win.selectionQuote || win.selectionQuote.length === 0) {
            win.selectionQuote = backend.rangeText(win.visualRangeStart(), win.visualRangeEnd());
            win.selectionPage = backend.page;
            win.selectionRectJson = "";
        }
        if (win.pdfSelectedRects && win.pdfSelectedRects.length > 0) {
            const first = win.pdfSelectedRects[0];
            const pt = pageFrame.mapToItem(readerSurface, first.x, first.y);
            win.selectionAnchorX = pt.x;
            win.selectionAnchorY = pt.y;
        } else {
            win.selectionAnchorX = Math.max(16, (readerSurface.width - 280) * 0.5);
            win.selectionAnchorY = 80;
        }
        win.visualMode = false;
        win.vimWordAnchor = -1;
        win.vimWordCursor = -1;
        win.selectionNoteMode = !!noteMode;
        win.selectionBarOpen = true;
        if (noteMode)
            selectionNoteInput.forceActiveFocus();
    }

    function readingFontFamilyName(family) {
        switch (family) {
        case "serif": return "serif";
        case "mono": return "monospace";
        default: return "sans-serif";
        }
    }

    function readingBgColor() {
        return backend.readingTheme === "sepia" ? "#f4ecd8"
             : (backend.readingTheme === "paper" ? "#faf9f5" : String(theme.background));
    }

    function readingTextColor() {
        return backend.readingTheme === "sepia" ? "#3b2f1e"
             : (backend.readingTheme === "paper" ? "#1f1f1d" : String(theme.foreground));
    }

    function readingMutedColor() {
        return backend.readingTheme === "sepia" ? "#6b5a42"
             : (backend.readingTheme === "paper" ? "#5a5a55" : String(theme.colors.muted || theme.foreground));
    }

    function blendHex(baseColor, overlayColor, alpha) {
        const b = Qt.colorEqual(baseColor, baseColor) ? Qt.darker(baseColor, 1.0) : Qt.rgba(0.1, 0.1, 0.1, 1.0);
        const o = Qt.darker(overlayColor, 1.0);
        const r = Math.max(0, Math.min(255, Math.round((b.r * (1 - alpha) + o.r * alpha) * 255)));
        const g = Math.max(0, Math.min(255, Math.round((b.g * (1 - alpha) + o.g * alpha) * 255)));
        const bl = Math.max(0, Math.min(255, Math.round((b.b * (1 - alpha) + o.b * alpha) * 255)));
        const hex = function(n) { return (n < 16 ? "0" : "") + n.toString(16); };
        return "#" + hex(r) + hex(g) + hex(bl);
    }

    function readingHighlightBg() {
        return win.blendHex(win.readingBgColor(), win.readingTextColor(), backend.readingTheme === "dark" ? 0.11 : 0.07);
    }

    function closeSelectionBar(clearNativeSelection) {
        win.selectionBarOpen = false;
        win.selectionNoteMode = false;
        win.selectionQuote = "";
        win.selectionRectJson = "";
        win.pdfSelectedRects = [];
        win.pdfSelectedNormRects = [];
        win.pdfSelectedPage = 0;
        selectionNoteInput.text = "";
        if (clearNativeSelection && fragment.selectedText.length > 0)
            fragment.deselect();
    }

    function openAnnotationPopover(ann, anchorX, anchorY) {
        if (!ann || !ann.id)
            return;
        win.closeSelectionBar(false);
        win.popoverConfirmDelete = false;
        win.popoverAnnotationId = String(ann.id);
        win.popoverNoteText = String(ann.note || "");
        win.popoverColor = String(ann.color || "yellow");
        popoverNoteInput.text = win.popoverNoteText;
        win.popoverAnchorX = anchorX;
        win.popoverAnchorY = anchorY;
        win.annotationPopoverOpen = true;
    }

    function closeAnnotationPopover() {
        win.annotationPopoverOpen = false;
        win.popoverConfirmDelete = false;
        win.popoverAnnotationId = "";
        win.popoverNoteText = "";
        popoverNoteInput.text = "";
    }

    function findAnnotationById(id) {
        const items = backend.annotations || [];
        const target = String(id || "");
        for (let i = 0; i < items.length; ++i) {
            if (items[i] && String(items[i].id || "") === target)
                return items[i];
        }
        return null;
    }

    function liveSelectionRectsFor(pageNum, targetImg) {
        if (!targetImg || win.pdfSelectedPage !== pageNum || !win.pdfSelectedNormRects || win.pdfSelectedNormRects.length === 0)
            return [];
        const pw = targetImg.paintedWidth > 0 ? targetImg.paintedWidth : targetImg.width;
        const ph = targetImg.paintedHeight > 0 ? targetImg.paintedHeight : targetImg.height;
        if (pw <= 0 || ph <= 0)
            return [];
        const padX = targetImg.x + (targetImg.width - pw) * 0.5;
        const padY = targetImg.y;
        const out = [];
        for (let i = 0; i < win.pdfSelectedNormRects.length; ++i) {
            const nr = win.pdfSelectedNormRects[i];
            if (!nr) continue;
            out.push({
                x: padX + Number(nr.x || 0) * pw,
                y: padY + Number(nr.y || 0) * ph,
                width: Math.max(2, Number(nr.w || 0) * pw),
                height: Math.max(2, Number(nr.h || 0) * ph)
            });
        }
        return out;
    }

    function commitSelectionHighlight(color) {
        const quote = win.selectionQuote.trim();
        if (!quote.length) {
            win.closeSelectionBar(true);
            return;
        }
        const safeColor = color || win.selectedNoteColor || "yellow";
        win.selectedNoteColor = safeColor;
        backend.addAnnotationQuote(quote, "", safeColor, win.selectionPage, win.selectionRectJson);
        win.closeSelectionBar(true);
    }

    function commitSelectionNote() {
        const quote = win.selectionQuote.trim();
        if (!quote.length) {
            win.closeSelectionBar(true);
            return;
        }
        backend.addAnnotationQuote(quote, selectionNoteInput.text, win.selectedNoteColor || "yellow",
                                   win.selectionPage, win.selectionRectJson);
        win.closeSelectionBar(true);
    }

    function askAboutSelection() {
        const snippet = win.visualSnippet(win.selectionQuote, false, 180);
        if (!snippet.length) {
            win.closeSelectionBar(true);
            return;
        }
        win.closeSelectionBar(true);
        question.text = qsTr("Sobre este pasaje: «%1»\n").arg(snippet);
        question.forceActiveFocus();
        question.cursorPosition = question.text.length;
    }

    function scrollToActiveFragment() {
        if (view.showingPdf || backend.activeFragmentStart < 0)
            return;
        if (backend.mode !== "reading" && !backend.followReader)
            return;
        const docPos = Math.max(0, Math.min(fragment.length, backend.activeFragmentDocPos));
        const r = fragment.positionToRectangle(docPos);
        const absY = view.pageMargin + reading.y + fragment.y + r.y;
        const topSafe = view.contentY + 40;
        const bottomSafe = view.contentY + view.height - 80;
        if (absY < topSafe || absY > bottomSafe) {
            const target = Math.max(0, Math.min(Math.max(0, view.contentHeight - view.height),
                                                absY - Math.round(view.height * 0.30)));
            view.smoothScrollTo(target);
        }
    }

    function computePdfWordSelection(pageNum, nx0, ny0, nx1, ny1, targetW, targetH, offsetX, offsetY) {
        const padX = offsetX || 0;
        const padY = offsetY || 0;
        const layout = backend.pageWordsFor(pageNum);
        const words = (layout && layout.words) ? layout.words : [];
        const lw = (layout && layout.width > 0) ? Number(layout.width) : 0;
        const lh = (layout && layout.height > 0) ? Number(layout.height) : 0;
        if (!words.length || targetW <= 0 || targetH <= 0)
            return { quote: "", rects: [], normRects: [], rectJson: "" };

        const minX = Math.min(nx0, nx1);
        const maxX = Math.max(nx0, nx1);
        const minY = Math.min(ny0, ny1);
        const maxY = Math.max(ny0, ny1);

        function normWord(w) {
            // Backend /words returns normalized [0..1] { x, y, w, h, line, block, text }.
            const lineVal = w.line !== undefined ? Number(w.line) : -1;
            const blockVal = w.block !== undefined ? Number(w.block) : -1;
            if (w.w !== undefined && w.h !== undefined) {
                const x0 = Math.max(0, Math.min(1, Number(w.x || 0)));
                const y0 = Math.max(0, Math.min(1, Number(w.y || 0)));
                return {
                    x0: x0,
                    y0: y0,
                    x1: Math.max(x0, Math.min(1, x0 + Number(w.w || 0))),
                    y1: Math.max(y0, Math.min(1, y0 + Number(w.h || 0))),
                    line: lineVal,
                    block: blockVal,
                    text: String(w.text || "")
                };
            }
            // Fallback for raw pdftotext PDF-point boxes { xMin, yMin, xMax, yMax, text }.
            const divW = lw > 0 ? lw : 1;
            const divH = lh > 0 ? lh : 1;
            const x0 = (w.xMin !== undefined ? Number(w.xMin) : Number(w.x || 0)) / divW;
            const y0 = (w.yMin !== undefined ? Number(w.yMin) : Number(w.y || 0)) / divH;
            const x1 = (w.xMax !== undefined ? Number(w.xMax) : (Number(w.x || 0) + Number(w.width || 0))) / divW;
            const y1 = (w.yMax !== undefined ? Number(w.yMax) : (Number(w.y || 0) + Number(w.height || 0))) / divH;
            return { x0: x0, y0: y0, x1: x1, y1: y1, line: lineVal, block: blockVal, text: String(w.text || "") };
        }

        function closestWordIndex(px, py) {
            let best = -1;
            let bestDist = 1e9;
            for (let i = 0; i < words.length; ++i) {
                const nw = normWord(words[i]);
                const cx = px < nw.x0 ? nw.x0 - px : (px > nw.x1 ? px - nw.x1 : 0);
                const cy = py < nw.y0 ? nw.y0 - py : (py > nw.y1 ? py - nw.y1 : 0);
                const d = cx * cx + cy * cy * 4.0;
                if (d < bestDist) {
                    bestDist = d;
                    best = i;
                }
            }
            return best;
        }

        let selected = [];
        const startIdx = closestWordIndex(nx0, ny0);
        const endIdx = closestWordIndex(nx1, ny1);
        if (startIdx >= 0 && endIdx >= 0) {
            const lo = Math.min(startIdx, endIdx);
            const hi = Math.max(startIdx, endIdx);
            const startW = normWord(words[startIdx]);
            const endW = normWord(words[endIdx]);
            const hasBlocks = startW.block >= 0 && endW.block >= 0;
            for (let i = lo; i <= hi; ++i) {
                const nw = normWord(words[i]);
                if (hasBlocks && nw.block >= 0 && startW.block === endW.block && nw.block !== startW.block)
                    continue;
                selected.push(nw);
            }
        } else {
            for (let i = 0; i < words.length; ++i) {
                const nw = normWord(words[i]);
                if (nw.x1 >= minX && nw.x0 <= maxX && nw.y1 >= minY && nw.y0 <= maxY)
                    selected.push(nw);
            }
        }
        if (!selected.length)
            return { quote: "", rects: [], normRects: [], rectJson: "" };

        const tokens = [];
        const lineRects = [];
        let unionX0 = 1e9, unionY0 = 1e9, unionX1 = -1e9, unionY1 = -1e9;
        let curLine = null;
        for (let i = 0; i < selected.length; ++i) {
            const w = selected[i];
            if (w.text.length > 0)
                tokens.push(w.text);
            unionX0 = Math.min(unionX0, w.x0);
            unionY0 = Math.min(unionY0, w.y0);
            unionX1 = Math.max(unionX1, w.x1);
            unionY1 = Math.max(unionY1, w.y1);
            const cy = (w.y0 + w.y1) * 0.5;
            let sameLine = false;
            if (curLine && w.x0 >= curLine.x0 - 0.02) {
                if (w.block >= 0 && curLine.block >= 0 && w.block !== curLine.block) {
                    sameLine = false;
                } else if (w.line >= 0 && curLine.line >= 0) {
                    sameLine = (w.line === curLine.line);
                } else {
                    sameLine = Math.abs(cy - curLine.cy) < Math.max(0.014, (w.y1 - w.y0) * 0.75);
                }
            }
            if (sameLine) {
                curLine.x0 = Math.min(curLine.x0, w.x0);
                curLine.y0 = Math.min(curLine.y0, w.y0);
                curLine.x1 = Math.max(curLine.x1, w.x1);
                curLine.y1 = Math.max(curLine.y1, w.y1);
                curLine.cy = (curLine.y0 + curLine.y1) * 0.5;
            } else {
                curLine = { x0: w.x0, y0: w.y0, x1: w.x1, y1: w.y1, cy: cy, line: w.line, block: w.block };
                lineRects.push(curLine);
            }
        }
        let normRects = [];
        for (let i = 0; i < lineRects.length; ++i) {
            const lr = lineRects[i];
            normRects.push({
                x: lr.x0,
                y: lr.y0,
                w: Math.max(0.002, lr.x1 - lr.x0),
                h: Math.max(0.002, lr.y1 - lr.y0)
            });
        }
        normRects = win.deoverlapLineStrips(normRects, 0.002);
        const scaledRects = [];
        for (let i = 0; i < normRects.length; ++i) {
            const nr = normRects[i];
            scaledRects.push({
                x: padX + nr.x * targetW,
                y: padY + nr.y * targetH,
                width: Math.max(2, nr.w * targetW),
                height: Math.max(2, nr.h * targetH)
            });
        }
        const imgW = (layout.imageSize && layout.imageSize.width > 0) ? Number(layout.imageSize.width)
                   : (pageImage.sourceSize.width > 0 ? Number(pageImage.sourceSize.width) : targetW);
        const imgH = (layout.imageSize && layout.imageSize.height > 0) ? Number(layout.imageSize.height)
                   : (pageImage.sourceSize.height > 0 ? Number(pageImage.sourceSize.height) : targetH);
        const cb = (layout && layout.cropBox && Number(layout.cropBox.w) > 0 && Number(layout.cropBox.h) > 0)
            ? layout.cropBox : null;
        const savedNormRects = cb
            ? normRects.map(function(nr) { return win.uncropNormRect(nr, cb); })
            : normRects;
        const savedUnion = cb
            ? win.uncropNormRect({ x: unionX0, y: unionY0, w: unionX1 - unionX0, h: unionY1 - unionY0 }, cb)
            : { x: unionX0, y: unionY0, w: unionX1 - unionX0, h: unionY1 - unionY0 };
        const rectObj = {
            locatable: true,
            x: savedUnion.x * imgW,
            y: savedUnion.y * imgH,
            width: Math.max(1, savedUnion.w * imgW),
            height: Math.max(1, savedUnion.h * imgH),
            imageWidth: imgW,
            imageHeight: imgH,
            normRects: savedNormRects
        };
        return {
            quote: tokens.join(" ").replace(/\s+/g, " ").trim(),
            rects: scaledRects,
            normRects: normRects,
            rectJson: JSON.stringify(rectObj)
        };
    }

    function statusLabel(mode) {
        switch (mode) {
        case "loading": return qsTr("Abriendo la biblioteca local…")
        case "reading": return qsTr("Leyendo")
        case "finished": return qsTr("Lectura finalizada")
        case "error": return qsTr("Sin conexión")
        default: return qsTr("En pausa")
        }
    }

    // Índice del libro abierto en el selector de la biblioteca.
    function indexOfBook(id) {
        for (let i = 0; i < backend.library.length; ++i)
            if (backend.library[i] && backend.library[i].id === id)
                return i;
        return 0;
    }

    function bookTitleById(id) {
        if (!id) return "";
        const books = backend.library || [];
        for (let i = 0; i < books.length; ++i) {
            if (books[i] && books[i].id === id)
                return books[i].title || id;
        }
        return id;
    }

    function filteredLibrary(query) {
        const books = backend.library || [];
        const q = String(query || "").trim().toLowerCase();
        if (q.length === 0)
            return books;
        const out = [];
        for (let i = 0; i < books.length; ++i) {
            const b = books[i];
            if (!b) continue;
            const hay = ((b.title || "") + " " + (b.kind || "")).toLowerCase();
            if (hay.indexOf(q) !== -1)
                out.push(b);
        }
        return out;
    }

    function openLibraryDialog() {
        win.priorFocusItem = win.activeFocusItem;
        libraryFilterInput.text = "";
        backend.refreshLibrary();
        libraryDialog.open();
        libraryFilterInput.forceActiveFocus();
    }

    function chapterTitleForPage(pageNum) {
        const toc = backend.toc || [];
        let title = "";
        for (let i = 0; i < toc.length; ++i) {
            const entry = toc[i];
            if (entry && (entry.page || 1) <= pageNum && entry.title)
                title = String(entry.title);
        }
        return title;
    }

    function pageForFragment(fragIdx) {
        const size = backend.size || 0;
        const pages = Math.max(1, backend.pages || 1);
        if (size <= 1) return 1;
        return Math.max(1, Math.min(pages, Math.round(1 + (fragIdx / (size - 1)) * (pages - 1))));
    }

    function scrubberTicks() {
        const toc = backend.toc || [];
        const pages = Math.max(1, backend.pages || 1);
        if (toc.length === 0 || pages <= 1)
            return [];
        const seen = {};
        const all = [];
        for (let i = 0; i < toc.length; ++i) {
            const ch = toc[i];
            if (!ch) continue;
            if (ch.level !== undefined && Number(ch.level) > 1) continue;
            const p = Math.max(1, Math.min(pages, ch.page || 1));
            if (seen[p]) continue;
            seen[p] = true;
            all.push({
                ratio: (p - 1) / (pages - 1),
                page: p,
                title: ch.title || ""
            });
        }
        const maxTicks = 24;
        if (all.length <= maxTicks)
            return all;
        const out = [];
        const step = (all.length - 1) / (maxTicks - 1);
        for (let i = 0; i < maxTicks; ++i) {
            out.push(all[Math.round(i * step)]);
        }
        return out;
    }

    function parsedHighlight() {
        try {
            const value = backend.highlight;
            return value ? JSON.parse(value) : ({ locatable: false });
        } catch (error) {
            // A stale or non-JSON response must not break the reader UI.
            return { locatable: false };
        }
    }

    // Geometría del rectángulo de resaltado sobre la página PDF, en
    // coordenadas de contenido del Flickable (se mueve con el desplazamiento).
    function annotationColor(name, alpha) {
        switch (name) {
        case "cyan":
        case "blue":
            return Qt.rgba(0.18, 0.72, 0.90, alpha);
        case "pink":
        case "rose":
            return Qt.rgba(0.95, 0.38, 0.62, alpha);
        case "green":
            return Qt.rgba(0.28, 0.80, 0.48, alpha);
        case "orange":
            return Qt.rgba(0.96, 0.56, 0.16, alpha);
        default:
            return Qt.rgba(0.96, 0.80, 0.18, alpha);
        }
    }

    function stripMarks(value) {
        return value ? String(value).replace(/<\/?mark>/g, "") : "";
    }

    function isBookmarkAnnotation(ann) {
        return !!(ann && String(ann.source || "").toLowerCase() === "bookmark");
    }

    function filteredAnnotations(filterMode) {
        const items = backend.annotations || [];
        if (!filterMode || filterMode === "all")
            return items;
        const wantBookmarks = filterMode === "bookmarks";
        const out = [];
        for (let i = 0; i < items.length; ++i) {
            const ann = items[i];
            if (win.isBookmarkAnnotation(ann) === wantBookmarks)
                out.push(ann);
        }
        return out;
    }

    function annotationFilterCounts() {
        const items = backend.annotations || [];
        let bookmarks = 0;
        for (let i = 0; i < items.length; ++i) {
            if (win.isBookmarkAnnotation(items[i]))
                ++bookmarks;
        }
        return {
            all: items.length,
            highlights: items.length - bookmarks,
            bookmarks: bookmarks
        };
    }

    function lastSevenDays() {
        const raw = (backend.readingStats && backend.readingStats.daily) ? backend.readingStats.daily : [];
        const slice = raw.length > 7 ? raw.slice(raw.length - 7) : raw;
        let maxSec = 0;
        for (let i = 0; i < slice.length; ++i) {
            const s = (slice[i] && slice[i].seconds) ? Number(slice[i].seconds) : 0;
            if (s > maxSec) maxSec = s;
        }
        const out = [];
        for (let i = 0; i < slice.length; ++i) {
            const entry = slice[i] || {};
            const sec = Number(entry.seconds || 0);
            const dStr = String(entry.date || "");
            const dayLabel = dStr.length >= 10 ? dStr.slice(8, 10) : dStr;
            out.push({
                date: dStr,
                dayLabel: dayLabel,
                seconds: sec,
                pages: Number(entry.pages || 0),
                ratio: maxSec > 0 ? Math.max(0.08, sec / maxSec) : 0
            });
        }
        return out;
    }

    function annotationStripsForPage(pageNum, targetImg) {
        if (!targetImg || !view.showingPdf || pageNum <= 0)
            return [];
        const pw = targetImg.paintedWidth > 0 ? targetImg.paintedWidth : targetImg.width;
        const ph = targetImg.paintedHeight > 0 ? targetImg.paintedHeight : targetImg.height;
        if (pw <= 0 || ph <= 0)
            return [];
        const padX = targetImg.x + (targetImg.width - pw) * 0.5;
        const padY = targetImg.y;
        const layout = backend.pageWordsFor(pageNum);
        const cb = (backend.autocrop && layout && layout.cropBox && Number(layout.cropBox.w) > 0 && Number(layout.cropBox.h) > 0)
            ? layout.cropBox : null;
        const items = backend.annotations || [];
        const result = [];
        for (let i = 0; i < items.length; ++i) {
            const ann = items[i];
            if (!ann)
                continue;
            const annPage = ann.page || 1;
            if (annPage !== pageNum)
                continue;
            const rawRect = ann.rect || ann.rect_json;
            if (!rawRect)
                continue;
            let rect = null;
            try {
                rect = typeof rawRect === "string" ? JSON.parse(rawRect) : rawRect;
            } catch (e) {
                continue;
            }
            if (!rect || rect.locatable === false)
                continue;

            const imgW = rect.imageWidth > 0 ? Number(rect.imageWidth) : 0;
            const imgH = rect.imageHeight > 0 ? Number(rect.imageHeight) : (imgW > 0 ? imgW * (ph / Math.max(1, pw)) : 0);
            const rawList = Array.isArray(rect.normRects) && rect.normRects.length > 0
                ? { items: rect.normRects, normalized: true }
                : (Array.isArray(rect.rects) && rect.rects.length > 0
                   ? { items: rect.rects, normalized: false }
                   : { items: [rect], normalized: false });

            const noteStr = String(ann.note || "");
            const hasNote = noteStr.trim().length > 0;
            let annStrips = [];
            for (let j = 0; j < rawList.items.length; ++j) {
                const r = rawList.items[j];
                if (!r) continue;
                let sx = 0, sy = 0, sw = 0, sh = 0;
                const isNorm = rawList.normalized || (r.w !== undefined && r.h !== undefined && !(r.imageWidth > 0));
                if (isNorm) {
                    let nr = {
                        x: Number(r.x || 0),
                        y: Number(r.y || 0),
                        w: r.w !== undefined ? Number(r.w) : Number(r.width || 0),
                        h: r.h !== undefined ? Number(r.h) : Number(r.height || 0)
                    };
                    if (cb)
                        nr = win.cropNormRect(nr, cb);
                    sx = padX + nr.x * pw;
                    sy = padY + nr.y * ph;
                    sw = nr.w * pw;
                    sh = nr.h * ph;
                } else {
                    const rw = r.imageWidth > 0 ? Number(r.imageWidth) : imgW;
                    const rh = r.imageHeight > 0 ? Number(r.imageHeight) : imgH;
                    if (rw <= 0 || rh <= 0) continue;
                    let nr = {
                        x: Number(r.x || 0) / rw,
                        y: Number(r.y || 0) / rh,
                        w: Number(r.width || 0) / rw,
                        h: Number(r.height || 0) / rh
                    };
                    if (cb)
                        nr = win.cropNormRect(nr, cb);
                    sx = padX + nr.x * pw;
                    sy = padY + nr.y * ph;
                    sw = nr.w * pw;
                    sh = nr.h * ph;
                }
                if (sw <= 0 || sh <= 0) continue;
                annStrips.push({
                    id: String(ann.id || ""),
                    ann: ann,
                    x: sx,
                    y: sy,
                    width: sw,
                    height: sh,
                    colorName: ann.color || "yellow",
                    hasNote: hasNote,
                    note: noteStr,
                    isFirstStrip: false
                });
            }
            annStrips = win.deoverlapLineStrips(annStrips, 2);
            for (let j = 0; j < annStrips.length; ++j) {
                annStrips[j].isFirstStrip = (j === 0);
                result.push(annStrips[j]);
            }
        }
        return result;
    }

    function hitTestAnnotationStrip(pageNum, targetImg, mx, my) {
        const strips = win.annotationStripsForPage(pageNum, targetImg);
        for (let i = strips.length - 1; i >= 0; --i) {
            const s = strips[i];
            if (mx >= s.x && mx <= s.x + s.width && my >= s.y && my <= s.y + s.height)
                return s;
        }
        return null;
    }

    function refreshHighlightGeometry() {
        const h = parsedHighlight();
        if (!h || !h.locatable || !view.showingPdf) {
            win.highlightStripsModel = [];
            highlightOverlay.visible = false;
            return;
        }
        const onRight = view.showingSpread && view.spreadRightPage > 0 && backend.page === view.spreadRightPage;
        const targetImg = onRight ? pageImageRight : pageImage;
        if (targetImg.sourceSize.width <= 0 || targetImg.width <= 0 || targetImg.height <= 0) {
            win.highlightStripsModel = [];
            highlightOverlay.visible = false;
            return;
        }
        const pw = targetImg.paintedWidth > 0 ? targetImg.paintedWidth : targetImg.width;
        const ph = targetImg.paintedHeight > 0 ? targetImg.paintedHeight : targetImg.height;
        const padX = targetImg.x + (targetImg.width - pw) * 0.5;
        const padY = targetImg.y;
        const imgW = h.imageWidth > 0 ? Number(h.imageWidth) : 0;
        const imgH = h.imageHeight > 0 ? Number(h.imageHeight) : (imgW > 0 ? imgW * (ph / Math.max(1, pw)) : 0);

        const rawList = Array.isArray(h.normRects) && h.normRects.length > 0
            ? { items: h.normRects, normalized: true }
            : (Array.isArray(h.rects) && h.rects.length > 0
               ? { items: h.rects, normalized: false }
               : { items: [h], normalized: false });

        const absStrips = [];
        for (let i = 0; i < rawList.items.length; ++i) {
            const r = rawList.items[i];
            if (!r) continue;
            let sx = 0, sy = 0, sw = 0, sh = 0;
            const isNorm = rawList.normalized || (r.w !== undefined && r.h !== undefined && !(r.imageWidth > 0));
            if (isNorm) {
                const nw = r.w !== undefined ? Number(r.w) : Number(r.width || 0);
                const nh = r.h !== undefined ? Number(r.h) : Number(r.height || 0);
                sx = padX + Number(r.x || 0) * pw;
                sy = padY + Number(r.y || 0) * ph;
                sw = nw * pw;
                sh = nh * ph;
            } else {
                const rw = r.imageWidth > 0 ? Number(r.imageWidth) : imgW;
                const rh = r.imageHeight > 0 ? Number(r.imageHeight) : imgH;
                if (rw <= 0 || rh <= 0) continue;
                sx = padX + (Number(r.x || 0) / rw) * pw;
                sy = padY + (Number(r.y || 0) / rh) * ph;
                sw = (Number(r.width || 0) / rw) * pw;
                sh = (Number(r.height || 0) / rh) * ph;
            }
            if (sw <= 0 || sh <= 0) continue;
            absStrips.push({ x: sx, y: sy, width: sw, height: sh });
        }

        if (absStrips.length === 0) {
            win.highlightStripsModel = [];
            highlightOverlay.visible = false;
            return;
        }

        let minX = absStrips[0].x, minY = absStrips[0].y;
        let maxX = absStrips[0].x + absStrips[0].width;
        let maxY = absStrips[0].y + absStrips[0].height;
        for (let i = 1; i < absStrips.length; ++i) {
            minX = Math.min(minX, absStrips[i].x);
            minY = Math.min(minY, absStrips[i].y);
            maxX = Math.max(maxX, absStrips[i].x + absStrips[i].width);
            maxY = Math.max(maxY, absStrips[i].y + absStrips[i].height);
        }

        const localStrips = [];
        for (let i = 0; i < absStrips.length; ++i) {
            localStrips.push({
                x: absStrips[i].x - minX,
                y: absStrips[i].y - minY,
                width: absStrips[i].width,
                height: absStrips[i].height
            });
        }

        const readingX = (view.contentWidth - reading.width) / 2;
        const offsetX = onRight ? pageFrameRight.x : 0;
        highlightOverlay.x = readingX + offsetX + minX;
        highlightOverlay.y = view.pageMargin + minY;
        highlightOverlay.width = maxX - minX;
        highlightOverlay.height = maxY - minY;
        win.highlightStripsModel = localStrips;
        highlightOverlay.visible = true;
    }

    // Centra el pasaje resaltado en el viewport. Respeta el zoom actual y el
    // modo foco; no lucha contra el desplazamiento manual salvo al cambiar de
    // fragmento, que es cuando el modo seguir lector debe actuar.
    function centerHighlight() {
        if (!backend.followReader) return;
        const h = parsedHighlight();
        if (!h || !h.locatable || !view.showingPdf) return;
        const rect = h;
        const onRight = view.showingSpread && view.spreadRightPage > 0 && backend.page === view.spreadRightPage;
        const targetImg = onRight ? pageImageRight : pageImage;
        if (rect.imageWidth <= 0 || targetImg.sourceSize.width <= 0 || targetImg.width <= 0 || targetImg.height <= 0) return;
        const pw = targetImg.paintedWidth > 0 ? targetImg.paintedWidth : targetImg.width;
        const ph = targetImg.paintedHeight > 0 ? targetImg.paintedHeight : targetImg.height;
        const padX = targetImg.x + (targetImg.width - pw) * 0.5;
        const padY = targetImg.y;
        const scaleX = pw / rect.imageWidth;
        const scaleY = rect.imageHeight > 0 ? ph / rect.imageHeight : scaleX;
        const rx = padX + rect.x * scaleX, ry = padY + rect.y * scaleY;
        const rw = rect.width * scaleX, rh = rect.height * scaleY;
        const readingX = (view.contentWidth - reading.width) / 2;
        const offsetX = onRight ? pageFrameRight.x : 0;
        const cx = readingX + offsetX + rx;
        const cy = view.pageMargin + ry;
        let tx = cx + rw / 2 - view.width / 2;
        let ty = cy + rh / 2 - view.height / 2;
        tx = Math.max(0, Math.min(view.contentWidth - view.width, tx));
        ty = Math.max(0, Math.min(view.contentHeight - view.height, ty));
        view.contentX = tx;
        view.contentY = ty;
    }

    function currentChapterTitle() {
        const toc = backend.toc || [];
        const cur = backend.page;
        let title = "";
        for (let i = 0; i < toc.length; ++i) {
            const entry = toc[i];
            if (entry && (entry.page || 1) <= cur && entry.title)
                title = String(entry.title);
        }
        return title;
    }

    function estimatedMinutesLeft() {
        const remaining = Math.max(0, backend.size - (backend.position + 1));
        if (remaining <= 0)
            return 0;
        const speed = Math.max(0.25, backend.playbackSpeed || 1.0);
        return Math.max(1, Math.round((remaining * 12) / speed / 60));
    }

    function jumpChapter(delta) {
        const toc = backend.toc || [];
        if (toc.length === 0) {
            if (delta > 0) backend.nextPage();
            else if (delta < 0) backend.previousPage();
            return;
        }
        const cur = backend.page;
        if (delta > 0) {
            for (let i = 0; i < toc.length; ++i) {
                const p = toc[i] ? (toc[i].page || 1) : 1;
                if (p > cur) {
                    backend.goToPage(p);
                    return;
                }
            }
            backend.nextPage();
        } else if (delta < 0) {
            for (let i = toc.length - 1; i >= 0; --i) {
                const p = toc[i] ? (toc[i].page || 1) : 1;
                if (p < cur) {
                    backend.goToPage(p);
                    return;
                }
            }
            backend.previousPage();
        }
    }

    function rebuildCommandCache() {
        const items = [
            { label: qsTr("Tema Oscuro"), hint: qsTr("Lectura"), kind: "action", run: function() { backend.setReadingTheme("dark"); } },
            { label: qsTr("Tema Sepia"), hint: qsTr("Lectura"), kind: "action", run: function() { backend.setReadingTheme("sepia"); } },
            { label: qsTr("Tema Papel"), hint: qsTr("Lectura"), kind: "action", run: function() { backend.setReadingTheme("paper"); } },
            { label: qsTr("Fuente Sans"), hint: qsTr("Tipografía"), kind: "action", run: function() { backend.setReadingFontFamily("sans"); } },
            { label: qsTr("Fuente Serif"), hint: qsTr("Tipografía"), kind: "action", run: function() { backend.setReadingFontFamily("serif"); } },
            { label: qsTr("Fuente Mono"), hint: qsTr("Tipografía"), kind: "action", run: function() { backend.setReadingFontFamily("mono"); } },
            { label: qsTr("Ancho 54ch"), hint: qsTr("Tipografía"), kind: "action", run: function() { backend.setReadingWidthCh(54); } },
            { label: qsTr("Ancho 64ch"), hint: qsTr("Tipografía"), kind: "action", run: function() { backend.setReadingWidthCh(64); } },
            { label: qsTr("Ancho 78ch"), hint: qsTr("Tipografía"), kind: "action", run: function() { backend.setReadingWidthCh(78); } },
            { label: qsTr("Alineación Izquierda"), hint: qsTr("Tipografía"), kind: "action", run: function() { backend.setReadingAlign("left"); } },
            { label: qsTr("Alineación Justificada"), hint: qsTr("Tipografía"), kind: "action", run: function() { backend.setReadingAlign("justify"); } },
            { label: qsTr("Alternar E-Ink"), hint: qsTr("Vista"), kind: "action", run: function() { backend.toggleEinkMode(); } },
            { label: qsTr("Alternar Recorte"), hint: qsTr("Vista"), kind: "action", run: function() { backend.toggleAutocrop(); } },
            { label: backend.spreadMode ? qsTr("Desactivar doble página") : qsTr("Activar doble página"), hint: "S", kind: "action", run: function() { backend.spreadMode = !backend.spreadMode; } },
            { label: qsTr("Modo foco"), hint: "Z", kind: "action", run: function() { win.focusMode = !win.focusMode; } },
            { label: qsTr("Enviar a Tablet"), hint: "Sync", kind: "action", run: function() { backend.sendCurrentBookToDevice("tablet"); } },
            { label: qsTr("Enviar a Kindle"), hint: "Sync", kind: "action", run: function() { backend.sendCurrentBookToDevice("kindle"); } },
            { label: qsTr("Sincronizar"), hint: "Sync", kind: "action", run: function() { backend.triggerSync(); } },
            { label: qsTr("Página anterior"), hint: "←", kind: "action", run: function() { backend.previousPage(); } },
            { label: qsTr("Página siguiente"), hint: "→", kind: "action", run: function() { backend.nextPage(); } },
            { label: qsTr("Fragmento anterior"), hint: "Shift+←", kind: "action", run: function() { backend.previousPart(); } },
            { label: qsTr("Fragmento siguiente"), hint: "Shift+→", kind: "action", run: function() { backend.nextPart(); } },
            { label: qsTr("Smart Jump"), hint: "Ctrl+J", kind: "action", run: function() { backend.smartJump(); } },
            { label: qsTr("Volver del salto"), hint: "Alt+←", kind: "action", run: function() { if (backend.canJumpBack) backend.jumpBack(); } },
            { label: qsTr("Avanzar salto"), hint: "Alt+→", kind: "action", run: function() { if (backend.canJumpForward) backend.jumpForward(); } },
            { label: qsTr("Marcar página"), hint: "M", kind: "action", run: function() {
                if (backend.size > 0) backend.addAnnotation(qsTr("Marcador · Pág. %1").arg(backend.page), "cyan");
            } },
            { label: qsTr("Resaltar fragmento"), hint: "Shift+H", kind: "action", run: function() {
                if (backend.size > 0) backend.addAnnotation("", win.selectedNoteColor || "yellow");
            } },
            { label: win.visualMode ? qsTr("Salir de selección visual") : qsTr("Selección visual"), hint: "V", kind: "action", run: function() {
                win.toggleVisualMode();
            } },
            { label: qsTr("Biblioteca visual"), hint: "Ctrl+L", kind: "action", stealsFocus: true, run: function() { win.openLibraryDialog(); } },
            { label: qsTr("Buscar en biblioteca"), hint: "Ctrl+Shift+F", kind: "action", stealsFocus: true, run: function() {
                backend.setSearchAllBooks(true);
                win.studyOpen = true;
                win.studyTab = 2;
                searchInput.forceActiveFocus();
            } },
            { label: qsTr("Ir a página"), hint: "Ctrl+G", kind: "action", stealsFocus: backend.pages > 1, run: function() {
                if (backend.pages > 1) {
                    goToPageInput.text = String(backend.page);
                    goToPageDialog.open();
                    goToPageInput.forceActiveFocus();
                    goToPageInput.selectAll();
                }
            } },
            { label: backend.textView ? qsTr("Ver página") : qsTr("Ver texto"), hint: "PDF", kind: "action", run: function() {
                if (backend.format === "pdf" && backend.size > 0) backend.toggleTextView();
            } },
            { label: qsTr("Abrir/cerrar panel de notas e índice"), hint: "Ctrl+B", kind: "action", run: function() { win.studyOpen = !win.studyOpen; } },
            { label: qsTr("Configuración"), hint: "Ctrl+,", kind: "action", stealsFocus: true, run: function() { settingsDialog.open(); } },
            { label: qsTr("Atajos de teclado"), hint: "?", kind: "action", stealsFocus: true, run: function() { help.open(); } }
        ];
        const books = backend.library || [];
        for (let i = 0; i < books.length; ++i) {
            const book = books[i];
            if (!book || !book.id) continue;
            const id = book.id;
            const title = book.title || id;
            items.push({
                label: qsTr("Libro · %1").arg(title),
                hint: qsTr("Abrir"),
                kind: "book",
                run: function() { backend.openBook(id); }
            });
        }
        const toc = backend.toc || [];
        for (let i = 0; i < toc.length; ++i) {
            const ch = toc[i];
            if (!ch || !ch.title) continue;
            const p = ch.page || 1;
            items.push({
                label: qsTr("Capítulo · %1 (p. %2)").arg(ch.title).arg(p),
                hint: qsTr("Índice"),
                kind: "chapter",
                run: function() { backend.goToPage(p); }
            });
        }
        for (let i = 0; i < items.length; ++i) {
            const it = items[i];
            it._search = ((it.label || "") + " " + (it.hint || "")).toLowerCase();
        }
        commandCache = items;
    }

    function filteredCommands(query) {
        const q = String(query || "").trim().toLowerCase();
        if (q.length === 0)
            return commandCache;
        const out = [];
        for (let i = 0; i < commandCache.length; ++i) {
            const it = commandCache[i];
            if (it._search.indexOf(q) !== -1)
                out.push(it);
        }
        return out;
    }

    Timer {
        id: vimGTimer
        interval: 500
        repeat: false
        onTriggered: win.vimGPending = false
    }

    Timer {
        id: vimQuitTimer
        interval: 150
        repeat: false
        onTriggered: Qt.quit()
    }

    Shortcut {
        sequence: "Ctrl+M"
        enabled: win.barControlsAvailable && backend.ready && !settingsDialog.opened
        onActivated: win.hide()
    }
    Shortcut { sequence: "Ctrl+,"; onActivated: settingsDialog.opened ? settingsDialog.close() : settingsDialog.open() }
    Shortcut { sequence: "Space"; enabled: win.readerShortcuts; onActivated: backend.toggle() }
    Shortcut { sequence: "Right"; enabled: win.readerShortcuts && backend.pages > 1; onActivated: backend.nextPage() }
    Shortcut { sequence: "Left"; enabled: win.readerShortcuts && backend.pages > 1; onActivated: backend.previousPage() }
    Shortcut { sequence: "Shift+Right"; enabled: win.readerShortcuts; onActivated: backend.nextPart() }
    Shortcut { sequence: "Shift+Left"; enabled: win.readerShortcuts; onActivated: backend.previousPart() }
    Shortcut { sequence: "Down"; enabled: win.readerShortcuts; onActivated: view.scrollWithPageTurn(Math.max(120, Math.round(view.height * 0.25))) }
    Shortcut { sequence: "Up"; enabled: win.readerShortcuts; onActivated: view.scrollWithPageTurn(-Math.max(120, Math.round(view.height * 0.25))) }
    Shortcut { sequence: "PageDown"; enabled: win.readerShortcuts && backend.pages > 1; onActivated: backend.nextPage() }
    Shortcut { sequence: "PageUp"; enabled: win.readerShortcuts && backend.pages > 1; onActivated: backend.previousPage() }
    Shortcut { sequence: "Ctrl+PageDown"; enabled: win.readerShortcuts; onActivated: win.jumpChapter(1) }
    Shortcut { sequence: "Ctrl+PageUp"; enabled: win.readerShortcuts; onActivated: win.jumpChapter(-1) }
    Shortcut {
        sequence: "Ctrl+K"
        enabled: backend.ready && !settingsDialog.opened
        onActivated: {
            win.priorFocusItem = win.activeFocusItem;
            commandPaletteInput.text = "";
            commandPaletteList.currentIndex = 0;
            commandPaletteDialog.open();
            commandPaletteInput.forceActiveFocus();
        }
    }
    Shortcut {
        sequence: "Ctrl+G"
        enabled: backend.ready && backend.pages > 1 && !settingsDialog.opened
        onActivated: {
            win.priorFocusItem = win.activeFocusItem;
            goToPageInput.text = String(backend.page);
            goToPageDialog.open();
            goToPageInput.forceActiveFocus();
            goToPageInput.selectAll();
        }
    }
    Shortcut { sequence: "Q"; enabled: !win.editingText && !settingsDialog.opened && !help.opened; onActivated: Qt.quit() }
    Shortcut { sequence: "Ctrl+Q"; onActivated: Qt.quit() }
    Shortcut { sequence: "?"; enabled: !win.editingText && !settingsDialog.opened; onActivated: help.opened ? help.close() : help.open() }
    Shortcut {
        sequence: "Ctrl+Return"
        enabled: !settingsDialog.opened && !backend.asking && question.text.trim().length > 0
        onActivated: {
            const q = question.text
            question.text = ""
            backend.ask(q)
        }
    }
    Shortcut { sequence: "Ctrl+Shift+V"; enabled: !settingsDialog.opened; onActivated: backend.toggleConversation() }
    Shortcut { sequence: "Ctrl+J"; enabled: !settingsDialog.opened && backend.ready; onActivated: backend.smartJump() }
    Shortcut { sequence: "Alt+Left"; enabled: !settingsDialog.opened && backend.canJumpBack; onActivated: backend.jumpBack() }
    Shortcut { sequence: "Alt+Right"; enabled: !settingsDialog.opened && backend.canJumpForward; onActivated: backend.jumpForward() }

    // Vim NORMAL mode navigation
    Shortcut {
        sequence: "H"
        enabled: win.readerShortcuts && !win.visualMode
        onActivated: {
            if (view.contentWidth > view.width + 4)
                view.pan(-1, 0);
            else if (backend.pages > 1)
                backend.previousPage();
        }
    }
    Shortcut {
        sequence: "L"
        enabled: win.readerShortcuts && !win.visualMode
        onActivated: {
            if (view.contentWidth > view.width + 4)
                view.pan(1, 0);
            else if (backend.pages > 1)
                backend.nextPage();
        }
    }
    Shortcut { sequence: "J"; enabled: win.readerShortcuts && !win.visualMode; onActivated: view.scrollWithPageTurn(Math.max(120, Math.round(view.height * 0.25))) }
    Shortcut { sequence: "K"; enabled: win.readerShortcuts && !win.visualMode; onActivated: view.scrollWithPageTurn(-Math.max(120, Math.round(view.height * 0.25))) }
    Shortcut { sequence: "D"; enabled: win.readerShortcuts && !win.visualMode; onActivated: view.scrollWithPageTurn(Math.max(180, Math.round(view.height * 0.5))) }
    Shortcut { sequence: "Ctrl+D"; enabled: win.readerShortcuts && !win.visualMode; onActivated: view.scrollWithPageTurn(Math.max(180, Math.round(view.height * 0.5))) }
    Shortcut { sequence: "U"; enabled: win.readerShortcuts && !win.visualMode; onActivated: view.scrollWithPageTurn(-Math.max(180, Math.round(view.height * 0.5))) }
    Shortcut { sequence: "Ctrl+U"; enabled: win.readerShortcuts && !win.visualMode; onActivated: view.scrollWithPageTurn(-Math.max(180, Math.round(view.height * 0.5))) }
    Shortcut {
        sequence: "G"
        enabled: win.readerShortcuts && !win.visualMode
        autoRepeat: false
        onActivated: {
            if (win.vimGPending) {
                win.vimGPending = false;
                vimGTimer.stop();
                backend.goToPage(1);
                view.contentY = 0;
            } else {
                win.vimGPending = true;
                vimGTimer.restart();
            }
        }
    }
    Shortcut {
        sequence: "Shift+G"
        enabled: win.readerShortcuts && !win.visualMode && backend.pages > 0
        autoRepeat: false
        onActivated: {
            win.vimGPending = false;
            vimGTimer.stop();
            backend.goToPage(backend.pages);
        }
    }
    Shortcut {
        sequence: "/"
        enabled: win.readerShortcuts && !win.visualMode
        autoRepeat: false
        onActivated: {
            backend.setSearchAllBooks(false);
            win.studyOpen = true;
            win.studyTab = 2;
            searchInput.forceActiveFocus();
        }
    }
    Shortcut { sequence: "N"; enabled: win.readerShortcuts && !win.visualMode; onActivated: win.stepSearchResult(1) }
    Shortcut { sequence: "Shift+N"; enabled: win.readerShortcuts && !win.visualMode; onActivated: win.stepSearchResult(-1) }
    Shortcut { sequence: ":"; enabled: win.readerShortcuts && !win.visualMode; autoRepeat: false; onActivated: win.openVimCommandBar() }

    // Vim VISUAL mode
    Shortcut { sequence: "V"; enabled: win.readerShortcuts; autoRepeat: false; onActivated: win.toggleVisualMode() }
    Shortcut { sequence: "J"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.extendVisualSelection(1) }
    Shortcut { sequence: "K"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.extendVisualSelection(-1) }
    Shortcut { sequence: "H"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.moveVimVisualCursor("h") }
    Shortcut { sequence: "L"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.moveVimVisualCursor("l") }
    Shortcut { sequence: "W"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.moveVimVisualCursor("w") }
    Shortcut { sequence: "B"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.moveVimVisualCursor("b") }
    Shortcut { sequence: "E"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.moveVimVisualCursor("e") }
    Shortcut { sequence: "0"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.moveVimVisualCursor("0") }
    Shortcut { sequence: "$"; enabled: win.readerShortcuts && win.visualMode; onActivated: win.moveVimVisualCursor("$") }
    Shortcut { sequence: "Y"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.commitVisualHighlight() }
    Shortcut { sequence: "1"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.commitVisualHighlightWithColor("yellow") }
    Shortcut { sequence: "2"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.commitVisualHighlightWithColor("cyan") }
    Shortcut { sequence: "3"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.commitVisualHighlightWithColor("pink") }
    Shortcut { sequence: "4"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.commitVisualHighlightWithColor("green") }
    Shortcut { sequence: "5"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.commitVisualHighlightWithColor("orange") }
    Shortcut { sequence: "Return"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.openSelectionBarForVisual(false) }
    Shortcut { sequence: "Enter"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.openSelectionBarForVisual(false) }
    Shortcut { sequence: "A"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.openSelectionBarForVisual(true) }
    Shortcut { sequence: "N"; enabled: win.readerShortcuts && win.visualMode; autoRepeat: false; onActivated: win.openSelectionBarForVisual(true) }

    Shortcut { sequence: "+"; enabled: win.readerShortcuts; onActivated: view.changeZoom(1) }
    Shortcut { sequence: "-"; enabled: win.readerShortcuts; onActivated: view.changeZoom(-1) }
    Shortcut { sequence: "0"; enabled: win.readerShortcuts && !win.visualMode; onActivated: view.setZoom(0) }
    Shortcut {
        sequence: "Z"
        enabled: win.readerShortcuts
        autoRepeat: false
        onActivated: win.focusMode = !win.focusMode
    }
    Shortcut {
        sequence: "Escape"
        enabled: (win.vimCommandOpen || win.selectionBarOpen || win.visualMode || win.focusMode || win.editingText || win.studyOpen) && !help.opened && !settingsDialog.opened && !commandPaletteDialog.opened && !goToPageDialog.opened && !libraryDialog.opened
        onActivated: {
            if (win.vimCommandOpen) win.closeVimCommandBar(true)
            else if (win.selectionBarOpen) win.closeSelectionBar(true)
            else if (win.visualMode) { win.visualMode = false; win.vimWordAnchor = -1; win.vimWordCursor = -1; }
            else if (win.focusMode) win.focusMode = false
            else if (win.editingText) view.forceActiveFocus()
            else if (win.studyOpen) win.studyOpen = false
        }
    }

    Shortcut {
        sequence: "F"
        enabled: win.readerShortcuts
        onActivated: backend.toggleFollowReader()
    }
    Shortcut {
        sequence: "S"
        enabled: win.readerShortcuts && backend.format === "pdf" && !backend.textView
        autoRepeat: false
        onActivated: backend.spreadMode = !backend.spreadMode
    }
    Shortcut {
        sequence: "M"
        enabled: win.readerShortcuts
        autoRepeat: false
        onActivated: backend.addAnnotation(qsTr("Marcador · Pág. %1").arg(backend.page), "cyan")
    }
    Shortcut {
        sequence: "Shift+H"
        enabled: win.readerShortcuts
        autoRepeat: false
        onActivated: backend.addAnnotation("", win.selectedNoteColor || "yellow")
    }
    Shortcut {
        sequence: "Ctrl+F"
        enabled: backend.ready && !settingsDialog.opened
        onActivated: {
            backend.setSearchAllBooks(false);
            win.studyOpen = true;
            win.studyTab = 2;
            searchInput.forceActiveFocus();
        }
    }
    Shortcut {
        sequence: "Ctrl+Shift+F"
        enabled: backend.ready && !settingsDialog.opened
        onActivated: {
            backend.setSearchAllBooks(true);
            win.studyOpen = true;
            win.studyTab = 2;
            searchInput.forceActiveFocus();
        }
    }
    Shortcut {
        sequence: "Ctrl+L"
        enabled: backend.ready && !settingsDialog.opened
        onActivated: {
            if (libraryDialog.opened)
                libraryDialog.close();
            else
                win.openLibraryDialog();
        }
    }
    Shortcut {
        sequence: "Ctrl+B"
        enabled: backend.ready && !settingsDialog.opened
        onActivated: win.studyOpen = !win.studyOpen
    }
    Shortcut {
        sequence: "["
        enabled: win.readerShortcuts
        onActivated: backend.setPlaybackSpeed(backend.playbackSpeed - 0.25)
    }
    Shortcut {
        sequence: "]"
        enabled: win.readerShortcuts
        onActivated: backend.setPlaybackSpeed(backend.playbackSpeed + 0.25)
    }

    // Loading a MediaPlayer starts FFmpeg's backend, which probes hardware
    // decoders on the GUI thread, so it waits for the first narration. Once
    // loaded it stays loaded and follows audioSource.
    Loader {
        id: audio
        active: backend.hasAudio
        sourceComponent: Item {
            MediaPlayer {
                id: player
                source: backend.audioSource
                playbackRate: backend.playbackSpeed
                autoPlay: true
                audioOutput: AudioOutput { volume: 1 }
                onSourceChanged: if (source.toString() !== "") play()
                onPlaybackStateChanged: if (playbackState === MediaPlayer.PlayingState) backend.audioStarted()
                onMediaStatusChanged: if (mediaStatus === MediaPlayer.EndOfMedia) backend.audioFinished()
                // Clearing the source on pause or seek is not a playback failure.
                onErrorOccurred: if (source.toString() !== "") backend.audioFailed()
            }
        }
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        Rectangle {
            id: toolbarBar
            Layout.fillWidth: true
            objectName: "toolbar"
            visible: !win.focusMode || win.focusTopPeek
            implicitHeight: toolbar.implicitHeight + 16
            color: theme.colors.lighter_background || theme.background

            HoverHandler {
                id: toolbarHover
                onHoveredChanged: {
                    if (!win.focusMode)
                        return;
                    if (hovered) {
                        focusTopHideTimer.stop();
                        win.focusTopPeek = true;
                    } else {
                        focusTopHideTimer.restart();
                    }
                }
            }

            RowLayout {
                id: toolbar
                anchors.fill: parent
                anchors.margins: 8
                spacing: 4

                IconButton {
                    objectName: "library"
                    glyph: "library"
                    text: qsTr("Biblioteca (Ctrl+L)")
                    enabled: backend.ready
                    onClicked: win.openLibraryDialog()
                }

                IconButton {
                    objectName: "import"
                    glyph: "import"
                    text: qsTr("Importar PDF o EPUB")
                    enabled: backend.ready
                    onClicked: backend.importBook()
                }

                Item {
                    Layout.fillWidth: true
                }

                IconButton {
                    objectName: "zoomOut"
                    glyph: "zoom-out"
                    text: qsTr("Alejar (-)")
                    enabled: backend.size > 0 && view.zoomLevel > view.minimumZoom
                    onClicked: view.changeZoom(-1)
                }

                IconButton {
                    objectName: "zoomIn"
                    glyph: "zoom-in"
                    text: qsTr("Acercar (+)")
                    enabled: backend.size > 0 && view.zoomLevel < view.maximumZoom
                    onClicked: view.changeZoom(1)
                }

                IconButton {
                    objectName: "spreadMode"
                    glyph: "spread"
                    text: backend.spreadMode ? qsTr("Una página (S)") : qsTr("Doble página (S)")
                    visible: backend.format === "pdf" && backend.size > 0 && !backend.textView && win.width >= 900
                    followed: backend.spreadMode
                    icon.color: backend.spreadMode ? theme.accentForeground : theme.foreground
                    enabled: backend.ready && backend.pages > 1
                    onClicked: backend.spreadMode = !backend.spreadMode
                }

                IconButton {
                    objectName: "textMode"
                    glyph: backend.textView ? "page" : "text"
                    text: backend.textView ? qsTr("Vista PDF") : qsTr("Vista de texto")
                    visible: backend.format === "pdf" && backend.size > 0
                    enabled: backend.ready
                    onClicked: backend.toggleTextView()
                }

                IconButton {
                    objectName: "previous"
                    glyph: "previous"
                    text: qsTr("Página anterior")
                    enabled: backend.page > 1
                    onClicked: backend.previousPage()
                }

                Label {
                    objectName: "pageIndicator"
                    visible: backend.pages > 1 && win.width >= 680
                    text: (view.showingSpread && view.spreadRightPage > 0)
                          ? qsTr("%1–%2/%3").arg(view.spreadLeftPage).arg(view.spreadRightPage).arg(backend.pages)
                          : qsTr("%1/%2").arg(backend.page).arg(backend.pages)
                    font.pixelSize: 12
                    color: pageIndicatorMouse.containsMouse ? theme.accent : (theme.colors.muted || theme.foreground)
                    opacity: pageIndicatorMouse.containsMouse ? 1.0 : 0.85
                    Layout.leftMargin: 2
                    Layout.rightMargin: 2
                    Accessible.role: Accessible.Button
                    Accessible.name: qsTr("Ir a página (Ctrl+G)")
                    ToolTip.visible: pageIndicatorMouse.containsMouse
                    ToolTip.delay: 200
                    ToolTip.text: qsTr("Ir a página (Ctrl+G)")

                    MouseArea {
                        id: pageIndicatorMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            win.priorFocusItem = win.activeFocusItem;
                            goToPageInput.text = String(backend.page);
                            goToPageDialog.open();
                            goToPageInput.forceActiveFocus();
                            goToPageInput.selectAll();
                        }
                    }
                }

                IconButton {
                    objectName: "next"
                    glyph: "next"
                    text: qsTr("Página siguiente")
                    enabled: backend.page < backend.pages
                    onClicked: backend.nextPage()
                }

                IconButton {
                    id: playButton
                    objectName: "play"
                    glyph: backend.mode === "reading" ? "pause" : "play"
                    text: backend.mode === "reading" ? qsTr("Pausar (Espacio)") : qsTr("Leer en voz alta (Espacio)")
                    ToolTip.text: text + " · " + win.statusLabel(backend.mode)
                    enabled: backend.ready && backend.size > 0
                    icon.color: enabled ? theme.accentForeground : theme.foreground
                    background: Rectangle {
                        radius: theme.radius
                        color: playButton.enabled ? theme.accent : "transparent"
                        opacity: playButton.down ? 0.75 : 1
                        border.width: playButton.visualFocus || playButton.hovered ? 1 : 0
                        border.color: theme.foreground
                    }
                    onClicked: backend.toggle()
                }

                IconButton {
                    objectName: "studyToggle"
                    glyph: "sidebar"
                    followed: win.studyOpen
                    icon.color: win.studyOpen ? theme.accentForeground : theme.foreground
                    text: qsTr("Notas, índice y búsqueda (Ctrl+B)")
                    enabled: backend.ready && backend.size > 0
                    onClicked: win.studyOpen = !win.studyOpen
                }
            }
        }

        Item {
            id: scrubber
            objectName: "readingScrubber"
            Layout.fillWidth: true
            Layout.preferredHeight: 10
            visible: !win.focusMode || win.focusTopPeek

            HoverHandler {
                id: scrubberHover
                onHoveredChanged: {
                    if (!win.focusMode)
                        return;
                    if (hovered) {
                        focusTopHideTimer.stop();
                        win.focusTopPeek = true;
                    } else {
                        focusTopHideTimer.restart();
                    }
                }
            }

            readonly property bool interactive: backend.ready && backend.size > 1
            readonly property real currentRatio: backend.size <= 0 ? 0
                : (backend.mode === "finished" ? 1.0
                   : (backend.size === 1 ? 0 : Math.max(0, Math.min(1, backend.position / (backend.size - 1)))))
            property bool scrubbing: false
            property real hoverRatio: 0
            readonly property int previewIdx: backend.size <= 1 ? 0
                : Math.round(Math.max(0, Math.min(1, hoverRatio)) * (backend.size - 1))
            readonly property int previewPage: win.pageForFragment(previewIdx)
            readonly property string previewChapter: win.chapterTitleForPage(previewPage)
            readonly property string previewText: {
                const base = qsTr("Pág. %1 / %2").arg(previewPage).arg(Math.max(1, backend.pages));
                return previewChapter.length > 0 ? (base + " · " + previewChapter) : base;
            }

            function ratioFromX(px) {
                return Math.max(0, Math.min(1, px / Math.max(1, width)));
            }

            function seekAtRatio(ratio) {
                if (backend.size <= 0)
                    return;
                const idx = backend.size <= 1 ? 0 : Math.round(ratio * (backend.size - 1));
                backend.seek(idx);
            }

            Rectangle {
                id: scrubberTrack
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                height: (scrubberMouse.containsMouse || scrubber.scrubbing) ? 4 : 3
                radius: height / 2
                color: theme.colors.selection

                Behavior on height { NumberAnimation { duration: 100 } }

                Rectangle {
                    id: scrubberFill
                    height: parent.height
                    radius: parent.radius
                    width: parent.width * (scrubber.scrubbing ? scrubber.hoverRatio : scrubber.currentRatio)
                    color: theme.accent
                }

                Repeater {
                    model: win.scrubberTicks()
                    delegate: Rectangle {
                        required property var modelData
                        objectName: "scrubberTick"
                        x: Math.max(0, Math.min(scrubberTrack.width - width, modelData.ratio * scrubberTrack.width - width / 2))
                        y: -1
                        width: 1.5
                        height: scrubberTrack.height + 2
                        radius: 1
                        color: theme.foreground
                        opacity: 0.35
                    }
                }
            }

            Rectangle {
                id: scrubberThumb
                visible: scrubber.interactive && (scrubberMouse.containsMouse || scrubber.scrubbing)
                width: 10
                height: 10
                radius: 5
                y: (parent.height - height) / 2
                x: Math.max(0, Math.min(parent.width - width,
                    (scrubber.scrubbing ? scrubber.hoverRatio : scrubber.currentRatio) * parent.width - width / 2))
                color: theme.accent
                border.color: theme.background
                border.width: 1
            }

            Timer {
                id: scrubberHoverTimer
                interval: 180
                repeat: false
                onTriggered: scrubber.hoverTooltipVisible = scrubberMouse.containsMouse && scrubber.interactive
            }

            property bool hoverTooltipVisible: false

            Rectangle {
                id: scrubberTooltip
                objectName: "scrubberTooltip"
                z: 50
                visible: scrubber.interactive && (scrubber.scrubbing || (scrubberMouse.containsMouse && scrubber.hoverTooltipVisible))
                width: Math.min(260, scrubberTooltipLabel.implicitWidth + 16)
                height: scrubberTooltipLabel.implicitHeight + 10
                x: Math.max(8, Math.min(scrubber.width - width - 8,
                    scrubber.hoverRatio * scrubber.width - width / 2))
                y: scrubber.height + 6
                radius: 6
                color: theme.colors.lighter_background || theme.background
                border.color: theme.colors.selection
                border.width: 1

                Label {
                    id: scrubberTooltipLabel
                    anchors.fill: parent
                    anchors.leftMargin: 8
                    anchors.rightMargin: 8
                    verticalAlignment: Text.AlignVCenter
                    text: scrubber.previewText
                    font.pixelSize: 11
                    color: theme.foreground
                    elide: Text.ElideRight
                    maximumLineCount: 1
                }
            }

            MouseArea {
                id: scrubberMouse
                anchors.fill: parent
                hoverEnabled: true
                enabled: scrubber.interactive
                cursorShape: scrubber.interactive ? Qt.PointingHandCursor : Qt.ArrowCursor

                onEntered: {
                    if (scrubber.interactive && !scrubber.scrubbing)
                        scrubberHoverTimer.restart();
                }
                onExited: {
                    scrubberHoverTimer.stop();
                    scrubber.hoverTooltipVisible = false;
                }
                onPressed: function(mouse) {
                    scrubberHoverTimer.stop();
                    scrubber.scrubbing = true;
                    scrubber.hoverRatio = scrubber.ratioFromX(mouse.x);
                }
                onPositionChanged: function(mouse) {
                    scrubber.hoverRatio = scrubber.ratioFromX(mouse.x);
                }
                onReleased: function(mouse) {
                    const r = scrubber.ratioFromX(mouse.x);
                    scrubber.hoverRatio = r;
                    scrubber.scrubbing = false;
                    scrubber.seekAtRatio(r);
                }
                onCanceled: {
                    scrubberHoverTimer.stop();
                    scrubber.scrubbing = false;
                    scrubber.hoverTooltipVisible = false;
                }
            }
        }

        ProgressBar {
            objectName: "narrationProgress"
            Layout.fillWidth: true
            visible: backend.savingNarration && !win.focusMode
            to: Math.max(1, backend.size)
            value: backend.narrationProgress
            Accessible.name: qsTr("Guardando narración")
        }

        // El indicador queda visible durante la lectura y también explica por
        // qué el modo no pudo activarse si falta el modelo o el micrófono.
        Rectangle {
            objectName: "conversationIndicator"
            Layout.fillWidth: true
            visible: backend.conversationEnabled || backend.conversationStatus.length > 0
            implicitHeight: conversationStatus.implicitHeight + 10
            color: theme.colors.selection || theme.background

            Label {
                id: conversationStatus
                objectName: "conversationStatus"
                anchors.fill: parent
                anchors.margins: 5
                text: backend.conversationStatus
                elide: Text.ElideRight
                color: theme.foreground
                Accessible.name: qsTr("Conversación por voz: %1").arg(backend.conversationStatus)
            }
        }

        // El área de lectura (con panel de estudio opcional al costado).
        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 0

        Rectangle {
            id: readerSurface
            Layout.fillWidth: true
            Layout.fillHeight: true
            color: win.readingBgColor()

        Flickable {
            id: view
            objectName: "readerView"
            anchors.top: parent.top
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.bottom: visualModeBanner.visible ? visualModeBanner.top : parent.bottom
            anchors.bottomMargin: visualModeBanner.visible ? 6 : 0

            readonly property bool showingPdf: backend.format === "pdf" && !backend.textView
            readonly property bool showingSpread: showingPdf && backend.spreadMode && win.width >= 900 && backend.pages > 1
            readonly property int spreadLeftPage: {
                const p = backend.page;
                if (p <= 1) return 1;
                return (p % 2 === 0) ? p : p - 1;
            }
            readonly property int spreadRightPage: {
                if (!showingSpread) return 0;
                const p = backend.page;
                if (p <= 1) return 0;
                const right = spreadLeftPage + 1;
                return right <= backend.pages ? right : 0;
            }
            readonly property real pageMargin: Math.min(32, width * 0.05)
            readonly property int minimumZoom: -3
            readonly property int maximumZoom: 6
            property int zoomLevel: 0
            readonly property real zoom: Math.pow(1.25, zoomLevel)
            property bool pendingScrollToBottom: false

            Timer {
                id: edgeTurnCooldown
                interval: 260
                repeat: false
            }

            function scrollWithPageTurn(deltaY) {
                const tol = 4;
                const maxY = Math.max(0, view.contentHeight - view.height);
                if (deltaY > 0 && view.contentY >= maxY - tol) {
                    if (backend.pages > 1 && backend.page < backend.pages && !edgeTurnCooldown.running) {
                        view.pendingScrollToBottom = false;
                        edgeTurnCooldown.restart();
                        backend.nextPage();
                        return;
                    }
                }
                if (deltaY < 0 && view.contentY <= tol) {
                    if (backend.pages > 1 && backend.page > 1 && !edgeTurnCooldown.running) {
                        view.pendingScrollToBottom = true;
                        edgeTurnCooldown.restart();
                        backend.previousPage();
                        return;
                    }
                }
                view.smoothScroll(deltaY);
            }

            function setZoom(level) {
                const nextLevel = Math.max(minimumZoom, Math.min(maximumZoom, level))
                if (nextLevel === zoomLevel)
                    return
                const centerRatio = (contentX + width / 2) / Math.max(1, contentWidth)
                zoomLevel = nextLevel
                contentX = Math.max(0, Math.min(contentWidth - width, centerRatio * contentWidth - width / 2))
                returnToBounds()
                win.refreshHighlightGeometry()
            }

            function changeZoom(delta) { setZoom(zoomLevel + delta) }

            function pan(horizontal, vertical) {
                const step = 40
                cancelFlick()
                smoothScrollAnim.stop()
                contentX = Math.max(0, Math.min(contentWidth - width, contentX + horizontal * step))
                contentY = Math.max(0, Math.min(contentHeight - height, contentY + vertical * step))
            }

            function smoothScrollTo(targetY) {
                const maxY = Math.max(0, contentHeight - height)
                const clamped = Math.max(0, Math.min(maxY, targetY))
                cancelFlick()
                smoothScrollAnim.stop()
                smoothScrollAnim.from = contentY
                smoothScrollAnim.to = clamped
                smoothScrollAnim.start()
            }

            function smoothScroll(deltaY) {
                smoothScrollTo(contentY + deltaY)
            }

            NumberAnimation {
                id: smoothScrollAnim
                target: view
                property: "contentY"
                duration: 140
                easing.type: Easing.OutCubic
            }

            clip: true
            interactive: false
            contentWidth: Math.max(width, reading.width + 2 * pageMargin)
            contentHeight: reading.height + 2 * pageMargin
            onWidthChanged: win.refreshHighlightGeometry()
            onContentWidthChanged: win.refreshHighlightGeometry()
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar {}
            ScrollBar.horizontal: ScrollBar {}

            Timer {
                id: pageWheelCooldown
                interval: 280
                repeat: false
            }

            WheelHandler {
                target: null
                enabled: backend.size > 0
                acceptedModifiers: Qt.ControlModifier
                onWheel: function(event) {
                    if (event.angleDelta.y !== 0)
                        view.changeZoom(event.angleDelta.y > 0 ? 1 : -1)
                }
            }

            WheelHandler {
                target: null
                enabled: backend.size > 0
                acceptedModifiers: Qt.NoModifier
                grabPermissions: PointerHandler.CanTakeOverFromAnything
                onWheel: function(event) {
                    const dy = event.pixelDelta.y !== 0 ? event.pixelDelta.y : event.angleDelta.y * 0.5
                    const dx = event.pixelDelta.x !== 0 ? event.pixelDelta.x : event.angleDelta.x * 0.5
                    if (backend.pages > 1 && !pageWheelCooldown.running && dy !== 0) {
                        if (dy < 0 && view.contentY + view.height >= view.contentHeight - 2) {
                            backend.nextPage()
                            pageWheelCooldown.start()
                            event.accepted = true
                            return
                        }
                        if (dy > 0 && view.contentY <= 2) {
                            backend.previousPage()
                            pageWheelCooldown.start()
                            event.accepted = true
                            return
                        }
                    }
                    const maxX = Math.max(0, view.contentWidth - view.width)
                    const maxY = Math.max(0, view.contentHeight - view.height)
                    if (dx !== 0)
                        view.contentX = Math.max(0, Math.min(maxX, view.contentX - dx))
                    if (dy !== 0) {
                        view.cancelFlick()
                        smoothScrollAnim.stop()
                        view.contentY = Math.max(0, Math.min(maxY, view.contentY - dy))
                    }
                    event.accepted = true
                }
            }

            ColumnLayout {
                id: reading
                objectName: "readingColumn"
                readonly property real spreadGap: 12
                readonly property real singleFrameWidth: (view.showingSpread && view.spreadRightPage > 0)
                                                         ? Math.max(100, (width - spreadGap) / 2)
                                                         : width
                readonly property real maxTextWidth: Math.round(backend.readingWidthCh * 11.25)
                x: (view.contentWidth - width) / 2
                y: view.pageMargin
                width: view.showingPdf
                       ? ((view.showingSpread && view.spreadRightPage > 0)
                          ? Math.min(1360, view.width - 2 * y) * view.zoom
                          : Math.min(760, view.width - 2 * y) * view.zoom)
                       : Math.min(maxTextWidth, view.width - 2 * y)
                spacing: 20

                TextEdit {
                    id: fragment
                    objectName: "fragment"
                    Layout.fillWidth: true
                    visible: !view.showingPdf
                    readOnly: true
                    selectByMouse: true
                    persistentSelection: true
                    wrapMode: TextEdit.Wrap
                    textFormat: TextEdit.RichText
                    text: {
                        const _blocks = backend.pageBlocks;
                        const _anns = backend.annotations;
                        const _s = backend.activeFragmentStart;
                        const _e = backend.activeFragmentEnd;
                        const _th = backend.readingTheme;
                        if (backend.size <= 0 || backend.pageText.length === 0)
                            return qsTr("Preparando el libro de muestra…");
                        return backend.pageRichText(win.readingTextColor(), win.readingHighlightBg(), win.readingMutedColor());
                    }
                    horizontalAlignment: backend.readingAlign === "justify" ? TextEdit.AlignJustify : TextEdit.AlignLeft
                    font.family: win.readingFontFamilyName(backend.readingFontFamily)
                    font.pixelSize: Math.round(backend.readingFontSize * view.zoom)
                    color: win.readingTextColor()
                    selectionColor: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, backend.readingTheme === "dark" ? 0.45 : 0.30)
                    selectedTextColor: win.readingTextColor()
                    onHeightChanged: {
                        if (view.pendingScrollToBottom) {
                            Qt.callLater(function() {
                                view.contentY = Math.max(0, view.contentHeight - view.height);
                                view.pendingScrollToBottom = false;
                            });
                        }
                    }
                    onLinkActivated: function(link) {
                        const s = String(link || "");
                        if (s.indexOf("ann:") === 0) {
                            const id = s.slice(4);
                            const ann = win.findAnnotationById(id);
                            if (ann) {
                                const r = positionToRectangle(Math.min(length, Math.max(0, cursorPosition)));
                                const pt = mapToItem(readerSurface, r.x, r.y);
                                win.openAnnotationPopover(ann, pt.x, pt.y);
                            }
                        }
                    }
                    onSelectedTextChanged: {
                        if (view.showingPdf || win.visualMode)
                            return;
                        const trimmed = selectedText.replace(/\u2029+/g, " ").replace(/\s+/g, " ").trim();
                        if (trimmed.length > 0) {
                            win.selectionQuote = trimmed;
                            win.selectionPage = backend.page;
                            win.selectionRectJson = "";
                            win.pdfSelectedRects = [];
                            const r = positionToRectangle(Math.min(selectionStart, selectionEnd));
                            const pt = mapToItem(readerSurface, r.x, r.y);
                            win.selectionAnchorX = pt.x;
                            win.selectionAnchorY = pt.y;
                            win.selectionBarOpen = true;
                        } else if (!win.selectionNoteMode && win.pdfSelectedRects.length === 0) {
                            win.selectionBarOpen = false;
                            win.selectionQuote = "";
                        }
                    }
                }

                RowLayout {
                    id: pageSpreadRow
                    objectName: "pageSpreadRow"
                    Layout.fillWidth: true
                    visible: view.showingPdf
                    spacing: reading.spreadGap

                    Rectangle {
                        id: pageFrame
                        objectName: "pageFrame"
                        Layout.fillWidth: true
                        Layout.alignment: Qt.AlignTop
                        Layout.preferredHeight: reading.singleFrameWidth * pageImage.lastAspectRatio
                        visible: view.showingPdf
                        radius: 4
                        color: backend.readingTheme === "sepia" ? "#f4ecd8" : "#faf9f5"
                        border.color: backend.readingTheme === "sepia" ? "#d4c4a4"
                                    : (backend.readingTheme === "paper" ? "#d8d6ce" : theme.colors.selection)
                        border.width: 1

                        Image {
                            id: pageImage
                            objectName: "pageImage"
                            property real lastAspectRatio: 1.414
                            anchors.fill: parent
                            anchors.margins: 1
                            visible: view.showingPdf
                            verticalAlignment: Image.AlignTop
                            asynchronous: true
                            cache: true
                            smooth: true
                            mipmap: true
                            source: {
                                const _rev = backend.pageImageUrl;
                                if (!view.showingPdf) return "";
                                if (view.showingSpread && view.spreadRightPage > 0)
                                    return backend.pageImageUrlFor(view.spreadLeftPage);
                                return backend.fastPageImageUrl;
                            }
                            onSourceChanged: {
                                if (view.pendingScrollToBottom) {
                                    Qt.callLater(function() {
                                        view.contentY = Math.max(0, view.contentHeight - view.height);
                                        view.pendingScrollToBottom = false;
                                    });
                                } else {
                                    view.contentY = 0;
                                }
                                win.refreshHighlightGeometry();
                                if (backend.followReader) win.centerHighlight();
                            }
                            onSourceSizeChanged: {
                                if (sourceSize.width > 0 && sourceSize.height > 0)
                                    lastAspectRatio = sourceSize.height / sourceSize.width
                                win.refreshHighlightGeometry()
                            }
                            onWidthChanged: win.refreshHighlightGeometry()
                            onPaintedWidthChanged: win.refreshHighlightGeometry()
                            onPaintedHeightChanged: {
                                win.refreshHighlightGeometry();
                                if (view.pendingScrollToBottom) {
                                    Qt.callLater(function() {
                                        view.contentY = Math.max(0, view.contentHeight - view.height);
                                        view.pendingScrollToBottom = false;
                                    });
                                }
                            }
                            fillMode: Image.PreserveAspectFit
                        }

                        // Persistent per-line annotations (left / single page)
                        Repeater {
                            model: {
                                const _anns = backend.annotations;
                                const _crop = backend.autocrop;
                                const _pwWords = backend.pageWords;
                                const _pw = pageImage.paintedWidth;
                                const _ph = pageImage.paintedHeight;
                                const _w = pageImage.width;
                                const _h = pageImage.height;
                                const pg = (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
                                return win.annotationStripsForPage(pg, pageImage);
                            }
                            delegate: Item {
                                required property var modelData
                                objectName: "annotationOverlay"
                                z: 1
                                x: modelData.x
                                y: modelData.y
                                width: modelData.width
                                height: modelData.height

                                Rectangle {
                                    anchors.fill: parent
                                    radius: 2
                                    color: win.annotationColor(modelData.colorName, modelData.hasNote ? 0.42 : 0.24)
                                    border.width: 0

                                    Rectangle {
                                        visible: modelData.hasNote
                                        height: 2
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.bottom: parent.bottom
                                        color: win.annotationColor(modelData.colorName, 0.90)
                                    }
                                }
                            }
                        }

                        // Live PDF drag-selected word boxes (left / single page)
                        Repeater {
                            model: {
                                const _pw = pageImage.paintedWidth;
                                const _ph = pageImage.paintedHeight;
                                const _w = pageImage.width;
                                const _h = pageImage.height;
                                const pg = (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
                                const norm = win.liveSelectionRectsFor(pg, pageImage);
                                return norm.length > 0 ? norm : (win.pdfSelectedPage === pg ? win.pdfSelectedRects : []);
                            }
                            delegate: Rectangle {
                                required property var modelData
                                objectName: "pdfSelectionRect"
                                z: 2
                                x: modelData.x
                                y: modelData.y
                                width: modelData.width
                                height: modelData.height
                                radius: 2
                                color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, win.visualMode ? 0.34 : 0.26)
                                border.width: win.visualMode ? 1 : 0
                                border.color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.72)
                            }
                        }

                        // Crisp vertical caret in PDF Visual mode
                        Rectangle {
                            id: vimVisualCaret
                            objectName: "vimVisualCaret"
                            z: 3
                            visible: win.visualMode && view.showingPdf && win.vimWordCursor >= 0 && geom.valid
                            readonly property var geom: {
                                if (!win.visualMode || !view.showingPdf || win.vimWordCursor < 0)
                                    return { valid: false, x: 0, y: 0, h: 16 };
                                const pg = (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
                                const layout = backend.pageWordsFor(pg);
                                const words = (layout && layout.words) ? layout.words : [];
                                if (!words.length)
                                    return { valid: false, x: 0, y: 0, h: 16 };
                                const lw = (layout && layout.width > 0) ? Number(layout.width) : 0;
                                const lh = (layout && layout.height > 0) ? Number(layout.height) : 0;
                                const pw = pageImage.paintedWidth > 0 ? pageImage.paintedWidth : pageImage.width;
                                const ph = pageImage.paintedHeight > 0 ? pageImage.paintedHeight : pageImage.height;
                                const padX = pageImage.x + (pageImage.width - pw) * 0.5;
                                const padY = pageImage.y;
                                const idx = Math.max(0, Math.min(words.length - 1, win.vimWordCursor));
                                const w = win.normalizedPdfWord(words[idx], lw, lh);
                                const xPos = win.vimWordCursor >= win.vimWordAnchor ? w.x1 : w.x0;
                                return {
                                    valid: true,
                                    x: padX + xPos * pw,
                                    y: padY + w.y0 * ph,
                                    h: Math.max(10, (w.y1 - w.y0) * ph)
                                };
                            }
                            x: geom.x
                            y: geom.y
                            width: 2
                            height: geom.h
                            radius: 1
                            color: theme.accent
                        }

                        MouseArea {
                            id: pdfDragArea
                            objectName: "pdfDragArea"
                            anchors.fill: parent
                            z: 3
                            visible: view.showingPdf
                            enabled: view.showingPdf && !win.editingText
                            acceptedButtons: Qt.LeftButton
                            hoverEnabled: true
                            preventStealing: true
                            cursorShape: Qt.IBeamCursor
                            property bool selecting: false
                            property real startX: 0
                            property real startY: 0
                            property var lastResult: null
                            property string hoveredNote: ""
                            ToolTip.visible: hoveredNote.length > 0 && !win.annotationPopoverOpen && !pdfDragArea.selecting && !pdfDragAreaRight.selecting
                            ToolTip.delay: 250
                            ToolTip.text: hoveredNote

                            onExited: hoveredNote = ""
                            onPressed: function(mouse) {
                                selecting = false;
                                hoveredNote = "";
                                startX = mouse.x;
                                startY = mouse.y;
                                lastResult = null;
                                const pg = (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
                                const layout = backend.pageWordsFor(pg);
                                if (!layout || !layout.words || layout.words.length === 0)
                                    backend.ensurePageWords(pg);
                                if (win.annotationPopoverOpen)
                                    win.closeAnnotationPopover();
                                if (win.selectionBarOpen && !win.selectionNoteMode)
                                    win.closeSelectionBar(false);
                                else {
                                    win.pdfSelectedRects = [];
                                    win.pdfSelectedNormRects = [];
                                }
                            }
                            onPositionChanged: function(mouse) {
                                if (!pressed) {
                                    if (win.annotationPopoverOpen || pdfDragArea.selecting || pdfDragAreaRight.selecting) {
                                        hoveredNote = "";
                                    } else {
                                        const pg = (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
                                        const hit = win.hitTestAnnotationStrip(pg, pageImage, mouse.x, mouse.y);
                                        hoveredNote = (hit && hit.hasNote) ? hit.note : "";
                                    }
                                    return;
                                }
                                hoveredNote = "";
                                if (pageImage.width <= 0 || pageImage.height <= 0)
                                    return;
                                const dx = mouse.x - startX;
                                const dy = mouse.y - startY;
                                if (!selecting && dx * dx + dy * dy < 25)
                                    return;
                                selecting = true;
                                const pw = pageImage.paintedWidth > 0 ? pageImage.paintedWidth : pageImage.width;
                                const ph = pageImage.paintedHeight > 0 ? pageImage.paintedHeight : pageImage.height;
                                const padX = pageImage.x + (pageImage.width - pw) * 0.5;
                                const padY = pageImage.y;
                                const nx0 = Math.max(0, Math.min(1, (startX - padX) / pw));
                                const ny0 = Math.max(0, Math.min(1, (startY - padY) / ph));
                                const nx1 = Math.max(0, Math.min(1, (mouse.x - padX) / pw));
                                const ny1 = Math.max(0, Math.min(1, (mouse.y - padY) / ph));
                                const pg = (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
                                const res = win.computePdfWordSelection(pg, nx0, ny0, nx1, ny1, pw, ph, padX, padY);
                                lastResult = res;
                                win.pdfSelectedPage = pg;
                                win.pdfSelectedRects = res.rects;
                                win.pdfSelectedNormRects = res.normRects || [];
                            }
                            onReleased: function(mouse) {
                                const wasSelecting = selecting;
                                selecting = false;
                                const pg = (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
                                if (wasSelecting && lastResult && lastResult.quote.length > 0) {
                                    const first = lastResult.rects[0];
                                    const pt = pageFrame.mapToItem(readerSurface, first ? first.x : mouse.x, first ? first.y : mouse.y);
                                    win.selectionQuote = lastResult.quote;
                                    win.selectionPage = pg;
                                    win.selectionRectJson = lastResult.rectJson;
                                    win.selectionAnchorX = pt.x;
                                    win.selectionAnchorY = pt.y;
                                    win.selectionNoteMode = false;
                                    win.selectionBarOpen = true;
                                } else if (!wasSelecting) {
                                    const hit = win.hitTestAnnotationStrip(pg, pageImage, mouse.x, mouse.y);
                                    if (hit && hit.ann) {
                                        const pt = pageFrame.mapToItem(readerSurface, hit.x, hit.y);
                                        win.openAnnotationPopover(hit.ann, pt.x, pt.y);
                                    } else {
                                        win.closeSelectionBar(false);
                                    }
                                }
                            }
                            onCanceled: {
                                selecting = false;
                                win.pdfSelectedRects = [];
                                win.pdfSelectedNormRects = [];
                            }
                        }
                    }

                    Rectangle {
                        id: pageFrameRight
                        objectName: "pageFrameRight"
                        Layout.fillWidth: true
                        Layout.alignment: Qt.AlignTop
                        Layout.preferredHeight: reading.singleFrameWidth * pageImageRight.lastAspectRatio
                        visible: view.showingSpread && view.spreadRightPage > 0
                        radius: 4
                        color: backend.readingTheme === "sepia" ? "#f4ecd8" : "#faf9f5"
                        border.color: backend.readingTheme === "sepia" ? "#d4c4a4"
                                    : (backend.readingTheme === "paper" ? "#d8d6ce" : theme.colors.selection)
                        border.width: 1

                        Image {
                            id: pageImageRight
                            objectName: "pageImageRight"
                            property real lastAspectRatio: 1.414
                            anchors.fill: parent
                            anchors.margins: 1
                            visible: view.showingSpread && view.spreadRightPage > 0
                            verticalAlignment: Image.AlignTop
                            asynchronous: true
                            cache: true
                            smooth: true
                            mipmap: true
                            source: {
                                const _rev = backend.pageImageUrl;
                                if (!view.showingSpread || view.spreadRightPage <= 0) return "";
                                return backend.pageImageUrlFor(view.spreadRightPage);
                            }
                            onSourceSizeChanged: {
                                if (sourceSize.width > 0 && sourceSize.height > 0)
                                    lastAspectRatio = sourceSize.height / sourceSize.width
                                win.refreshHighlightGeometry()
                            }
                            onWidthChanged: win.refreshHighlightGeometry()
                            onPaintedWidthChanged: win.refreshHighlightGeometry()
                            onPaintedHeightChanged: win.refreshHighlightGeometry()
                            fillMode: Image.PreserveAspectFit
                        }

                        // Persistent per-line annotations (right page of spread)
                        Repeater {
                            model: {
                                const _anns = backend.annotations;
                                const _crop = backend.autocrop;
                                const _pwWords = backend.pageWords;
                                const _pw = pageImageRight.paintedWidth;
                                const _ph = pageImageRight.paintedHeight;
                                const _w = pageImageRight.width;
                                const _h = pageImageRight.height;
                                if (!view.showingSpread || view.spreadRightPage <= 0)
                                    return [];
                                return win.annotationStripsForPage(view.spreadRightPage, pageImageRight);
                            }
                            delegate: Item {
                                required property var modelData
                                objectName: "annotationOverlay"
                                z: 1
                                x: modelData.x
                                y: modelData.y
                                width: modelData.width
                                height: modelData.height

                                Rectangle {
                                    anchors.fill: parent
                                    radius: 2
                                    color: win.annotationColor(modelData.colorName, modelData.hasNote ? 0.42 : 0.24)
                                    border.width: 0

                                    Rectangle {
                                        visible: modelData.hasNote
                                        height: 2
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.bottom: parent.bottom
                                        color: win.annotationColor(modelData.colorName, 0.90)
                                    }
                                }
                            }
                        }

                        // Live PDF drag-selected word boxes (right page of spread)
                        Repeater {
                            model: {
                                if (!view.showingSpread || view.spreadRightPage <= 0)
                                    return [];
                                const _pw = pageImageRight.paintedWidth;
                                const _ph = pageImageRight.paintedHeight;
                                const _w = pageImageRight.width;
                                const _h = pageImageRight.height;
                                const norm = win.liveSelectionRectsFor(view.spreadRightPage, pageImageRight);
                                return norm.length > 0 ? norm : (win.pdfSelectedPage === view.spreadRightPage ? win.pdfSelectedRects : []);
                            }
                            delegate: Rectangle {
                                required property var modelData
                                objectName: "pdfSelectionRectRight"
                                z: 2
                                x: modelData.x
                                y: modelData.y
                                width: modelData.width
                                height: modelData.height
                                radius: 2
                                color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, win.visualMode ? 0.34 : 0.26)
                                border.width: win.visualMode ? 1 : 0
                                border.color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.72)
                            }
                        }

                        MouseArea {
                            id: pdfDragAreaRight
                            objectName: "pdfDragAreaRight"
                            anchors.fill: parent
                            z: 3
                            visible: view.showingSpread && view.spreadRightPage > 0
                            enabled: visible && !win.editingText
                            acceptedButtons: Qt.LeftButton
                            hoverEnabled: true
                            preventStealing: true
                            cursorShape: Qt.IBeamCursor
                            property bool selecting: false
                            property real startX: 0
                            property real startY: 0
                            property var lastResult: null
                            property string hoveredNote: ""
                            ToolTip.visible: hoveredNote.length > 0 && !win.annotationPopoverOpen && !pdfDragArea.selecting && !pdfDragAreaRight.selecting
                            ToolTip.delay: 250
                            ToolTip.text: hoveredNote

                            onExited: hoveredNote = ""
                            onPressed: function(mouse) {
                                selecting = false;
                                hoveredNote = "";
                                startX = mouse.x;
                                startY = mouse.y;
                                lastResult = null;
                                const pg = view.spreadRightPage;
                                const layout = backend.pageWordsFor(pg);
                                if (!layout || !layout.words || layout.words.length === 0)
                                    backend.ensurePageWords(pg);
                                if (win.annotationPopoverOpen)
                                    win.closeAnnotationPopover();
                                if (win.selectionBarOpen && !win.selectionNoteMode)
                                    win.closeSelectionBar(false);
                                else {
                                    win.pdfSelectedRects = [];
                                    win.pdfSelectedNormRects = [];
                                    win.pdfSelectedPage = 0;
                                }
                            }
                            onPositionChanged: function(mouse) {
                                if (!pressed) {
                                    if (win.annotationPopoverOpen || pdfDragArea.selecting || pdfDragAreaRight.selecting) {
                                        hoveredNote = "";
                                    } else {
                                        const pg = view.spreadRightPage;
                                        const hit = win.hitTestAnnotationStrip(pg, pageImageRight, mouse.x, mouse.y);
                                        hoveredNote = (hit && hit.hasNote) ? hit.note : "";
                                    }
                                    return;
                                }
                                hoveredNote = "";
                                if (pageImageRight.width <= 0 || pageImageRight.height <= 0)
                                    return;
                                const dx = mouse.x - startX;
                                const dy = mouse.y - startY;
                                if (!selecting && dx * dx + dy * dy < 25)
                                    return;
                                selecting = true;
                                const pw = pageImageRight.paintedWidth > 0 ? pageImageRight.paintedWidth : pageImageRight.width;
                                const ph = pageImageRight.paintedHeight > 0 ? pageImageRight.paintedHeight : pageImageRight.height;
                                const padX = pageImageRight.x + (pageImageRight.width - pw) * 0.5;
                                const padY = pageImageRight.y;
                                const nx0 = Math.max(0, Math.min(1, (startX - padX) / pw));
                                const ny0 = Math.max(0, Math.min(1, (startY - padY) / ph));
                                const nx1 = Math.max(0, Math.min(1, (mouse.x - padX) / pw));
                                const ny1 = Math.max(0, Math.min(1, (mouse.y - padY) / ph));
                                const pg = view.spreadRightPage;
                                const res = win.computePdfWordSelection(pg, nx0, ny0, nx1, ny1, pw, ph, padX, padY);
                                lastResult = res;
                                win.pdfSelectedPage = pg;
                                win.pdfSelectedRects = res.rects;
                                win.pdfSelectedNormRects = res.normRects || [];
                            }
                            onReleased: function(mouse) {
                                const wasSelecting = selecting;
                                selecting = false;
                                const pg = view.spreadRightPage;
                                if (wasSelecting && lastResult && lastResult.quote.length > 0) {
                                    const first = lastResult.rects[0];
                                    const pt = pageFrameRight.mapToItem(readerSurface, first ? first.x : mouse.x, first ? first.y : mouse.y);
                                    win.selectionQuote = lastResult.quote;
                                    win.selectionPage = pg;
                                    win.selectionRectJson = lastResult.rectJson;
                                    win.selectionAnchorX = pt.x;
                                    win.selectionAnchorY = pt.y;
                                    win.selectionNoteMode = false;
                                    win.selectionBarOpen = true;
                                } else if (!wasSelecting) {
                                    const hit = win.hitTestAnnotationStrip(pg, pageImageRight, mouse.x, mouse.y);
                                    if (hit && hit.ann) {
                                        const pt = pageFrameRight.mapToItem(readerSurface, hit.x, hit.y);
                                        win.openAnnotationPopover(hit.ann, pt.x, pt.y);
                                    } else {
                                        win.closeSelectionBar(false);
                                    }
                                }
                            }
                            onCanceled: {
                                selecting = false;
                                win.pdfSelectedRects = [];
                                win.pdfSelectedNormRects = [];
                                win.pdfSelectedPage = 0;
                            }
                        }
                    }
                }

            }

            // Indicador discreto de lectura activa en EPUB/Reflow (riel vertical).
            Rectangle {
                id: epubReadingRail
                objectName: "epubReadingRail"
                visible: !view.showingPdf && backend.size > 0 && backend.activeFragmentStart >= 0 && fragment.length > 0
                readonly property rect activeRect: {
                    const _s = backend.activeFragmentStart;
                    const _e = backend.activeFragmentEnd;
                    const _p = backend.activeFragmentDocPos;
                    const _w = fragment.width;
                    const _h = fragment.height;
                    if (!visible)
                        return Qt.rect(0, 0, 0, 16);
                    const docPos = Math.max(0, Math.min(fragment.length, _p));
                    return fragment.positionToRectangle(docPos);
                }
                x: Math.max(4, reading.x + fragment.x - 10)
                y: reading.y + fragment.y + activeRect.y + 2
                width: 3
                height: Math.max(16, activeRect.height - 4)
                radius: 1.5
                color: theme.accent
            }

            // Guía de lectura en voz alta sobre la página PDF (fondo neutro muy sutil
            // + línea inferior de acento + riel vertical, distinta de los resaltados).
            Item {
                id: highlightOverlay
                objectName: "highlightOverlay"
                visible: win.highlightStripsModel.length > 0

                Rectangle {
                    id: pdfReadingRail
                    objectName: "pdfReadingRail"
                    x: -8
                    y: 0
                    width: 3
                    height: parent.height
                    radius: 1.5
                    color: theme.accent
                }

                Repeater {
                    model: win.highlightStripsModel
                    delegate: Rectangle {
                        required property var modelData
                        objectName: "highlightStrip"
                        x: modelData.x
                        y: modelData.y
                        width: modelData.width
                        height: modelData.height
                        color: Qt.rgba(0.12, 0.14, 0.18, 0.08)
                        border.width: 0
                        radius: 2

                        Rectangle {
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.bottom: parent.bottom
                            height: 1.5
                            color: Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.55)
                        }
                    }
                }
            }
        }

            // Subtle edge-click zones to turn pages (non-dragging single tap only).
            Item {
                id: edgePrevZone
                objectName: "edgePrevZone"
                anchors.top: parent.top
                anchors.bottom: parent.bottom
                anchors.left: parent.left
                width: Math.min(48, Math.max(28, Math.round(parent.width * 0.06)))
                z: 5
                visible: backend.pages > 1 && backend.page > 1 && !win.editingText

                HoverHandler { id: edgePrevHover }
                TapHandler {
                    enabled: parent.visible && !win.selectionBarOpen && !pdfDragArea.selecting && !pdfDragAreaRight.selecting
                    gesturePolicy: TapHandler.ReleaseWithinBounds
                    grabPermissions: PointerHandler.TakeOverForbidden
                    onTapped: backend.previousPage()
                }
                Rectangle {
                    anchors.verticalCenter: parent.verticalCenter
                    anchors.left: parent.left
                    anchors.leftMargin: 6
                    width: 28
                    height: 52
                    radius: 14
                    color: theme.colors.selection || theme.background
                    opacity: edgePrevHover.hovered ? 0.55 : 0.0
                    Behavior on opacity { NumberAnimation { duration: 120 } }
                    Label {
                        anchors.centerIn: parent
                        text: "‹"
                        font.pixelSize: 22
                        color: theme.foreground
                    }
                }
            }

            Item {
                id: edgeNextZone
                objectName: "edgeNextZone"
                anchors.top: parent.top
                anchors.bottom: parent.bottom
                anchors.right: parent.right
                anchors.rightMargin: 14
                width: Math.min(48, Math.max(28, Math.round(parent.width * 0.06)))
                z: 5
                visible: backend.pages > 1 && backend.page < backend.pages && !win.editingText

                HoverHandler { id: edgeNextHover }
                TapHandler {
                    enabled: parent.visible && !win.selectionBarOpen && !pdfDragArea.selecting && !pdfDragAreaRight.selecting
                    gesturePolicy: TapHandler.ReleaseWithinBounds
                    grabPermissions: PointerHandler.TakeOverForbidden
                    onTapped: backend.nextPage()
                }
                Rectangle {
                    anchors.verticalCenter: parent.verticalCenter
                    anchors.right: parent.right
                    anchors.rightMargin: 2
                    width: 28
                    height: 52
                    radius: 14
                    color: theme.colors.selection || theme.background
                    opacity: edgeNextHover.hovered ? 0.55 : 0.0
                    Behavior on opacity { NumberAnimation { duration: 120 } }
                    Label {
                        anchors.centerIn: parent
                        text: "›"
                        font.pixelSize: 22
                        color: theme.foreground
                    }
                }
            }

            // Floating non-blocking table summary card.
            Rectangle {
                id: tableSummaryCard
                objectName: "tableSummaryCard"
                visible: backend.tableSummaryText.length > 0
                anchors.top: parent.top
                anchors.right: parent.right
                anchors.margins: 14
                z: 18
                width: Math.min(340, Math.max(220, parent.width - 28))
                implicitHeight: tableSummaryCol.implicitHeight + 16
                radius: 8
                color: theme.colors.lighter_background || theme.background
                border.color: theme.accent
                border.width: 1

                ColumnLayout {
                    id: tableSummaryCol
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 4

                    RowLayout {
                        Layout.fillWidth: true
                        Label {
                            Layout.fillWidth: true
                            text: qsTr("Resumen de tabla")
                            font.pixelSize: 11
                            font.bold: true
                            color: theme.accent
                        }
                        ToolButton {
                            text: "×"
                            implicitWidth: 24
                            implicitHeight: 24
                            Accessible.name: qsTr("Cerrar resumen de tabla")
                            onClicked: backend.clearTableSummary()
                        }
                    }

                    Label {
                        Layout.fillWidth: true
                        text: backend.tableSummaryText
                        wrapMode: Text.Wrap
                        font.pixelSize: 12
                        color: theme.foreground
                    }
                }
            }

            // Compact floating highlight/note/ask bar for freehand mouse selection.
            Rectangle {
                id: selectionActionBar
                objectName: "selectionActionBar"
                visible: win.selectionBarOpen && win.selectionQuote.length > 0
                z: 30
                radius: 10
                color: theme.colors.lighter_background || theme.background
                border.color: theme.accent
                border.width: 1
                implicitWidth: Math.min(Math.max(220, parent.width - 24), selectionBarCol.implicitWidth + 16)
                implicitHeight: selectionBarCol.implicitHeight + 12
                width: implicitWidth
                x: Math.max(12, Math.min(parent.width - width - 12, win.selectionAnchorX))
                y: {
                    const above = win.selectionAnchorY - height - 10;
                    if (above >= 12) return above;
                    return Math.max(12, Math.min(parent.height - height - 12, win.selectionAnchorY + 28));
                }

                ColumnLayout {
                    id: selectionBarCol
                    anchors.fill: parent
                    anchors.margins: 6
                    spacing: 6

                    RowLayout {
                        spacing: 6

                        Label {
                            text: qsTr("Resaltar")
                            font.pixelSize: 11
                            font.weight: Font.Medium
                            color: theme.foreground
                            opacity: 0.9
                        }

                        Repeater {
                            model: ["yellow", "cyan", "pink", "green", "orange"]
                            delegate: Rectangle {
                                required property string modelData
                                objectName: "selectionColorDot_" + modelData
                                width: 18
                                height: 18
                                radius: 9
                                color: win.annotationColor(modelData, 0.9)
                                border.width: win.selectedNoteColor === modelData ? 2 : 1
                                border.color: win.selectedNoteColor === modelData ? theme.foreground : "transparent"
                                Accessible.role: Accessible.Button
                                Accessible.name: qsTr("Resaltar en %1").arg(modelData)
                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: win.commitSelectionHighlight(modelData)
                                }
                            }
                        }

                        Button {
                            objectName: "selectionNoteBtn"
                            text: qsTr("Nota")
                            implicitHeight: 26
                            leftPadding: 8
                            rightPadding: 8
                            topPadding: 2
                            bottomPadding: 2
                            font.pixelSize: 11
                            onClicked: {
                                win.selectionNoteMode = !win.selectionNoteMode;
                                if (win.selectionNoteMode)
                                    selectionNoteInput.forceActiveFocus();
                            }
                        }

                        Button {
                            objectName: "selectionAskBtn"
                            text: qsTr("Preguntar")
                            implicitHeight: 26
                            leftPadding: 8
                            rightPadding: 8
                            topPadding: 2
                            bottomPadding: 2
                            font.pixelSize: 11
                            onClicked: win.askAboutSelection()
                        }

                        ToolButton {
                            text: "×"
                            implicitWidth: 24
                            implicitHeight: 24
                            Accessible.name: qsTr("Cerrar barra de selección")
                            onClicked: win.closeSelectionBar(true)
                        }
                    }

                    RowLayout {
                        visible: win.selectionNoteMode
                        Layout.fillWidth: true
                        spacing: 4

                        TextField {
                            id: selectionNoteInput
                            objectName: "selectionNoteInput"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 140
                            placeholderText: qsTr("Escribí tu nota…")
                            topPadding: 6
                            bottomPadding: 6
                            font.pixelSize: 12
                            onAccepted: win.commitSelectionNote()
                            Keys.onEscapePressed: function(event) {
                                win.selectionNoteMode = false;
                                event.accepted = true;
                            }
                        }

                        Button {
                            objectName: "selectionSaveNoteBtn"
                            text: qsTr("Guardar")
                            highlighted: true
                            implicitHeight: 28
                            leftPadding: 8
                            rightPadding: 8
                            topPadding: 2
                            bottomPadding: 2
                            font.pixelSize: 11
                            onClicked: win.commitSelectionNote()
                        }
                    }
                }
            }

            // Interactive annotation popover (click highlight or note badge).
            Rectangle {
                id: annotationPopover
                objectName: "annotationPopover"
                visible: win.annotationPopoverOpen && win.popoverAnnotationId.length > 0
                z: 32
                radius: 10
                color: theme.colors.lighter_background || theme.background
                border.color: theme.accent
                border.width: 1
                width: Math.min(290, Math.max(220, parent.width - 24))
                implicitHeight: popoverCol.implicitHeight + 16
                x: Math.max(12, Math.min(parent.width - width - 12, win.popoverAnchorX))
                y: {
                    const above = win.popoverAnchorY - height - 10;
                    if (above >= 12) return above;
                    return Math.max(12, Math.min(parent.height - height - 12, win.popoverAnchorY + 24));
                }

                ColumnLayout {
                    id: popoverCol
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 6

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6

                        Repeater {
                            model: ["yellow", "cyan", "pink", "green", "orange"]
                            delegate: Rectangle {
                                required property string modelData
                                objectName: "popoverColorDot_" + modelData
                                width: 18
                                height: 18
                                radius: 9
                                color: win.annotationColor(modelData, 0.92)
                                border.width: win.popoverColor === modelData ? 2 : 1
                                border.color: win.popoverColor === modelData ? theme.foreground : "transparent"
                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: {
                                        win.popoverColor = modelData;
                                        backend.updateAnnotation(win.popoverAnnotationId, popoverNoteInput.text, modelData);
                                    }
                                }
                            }
                        }

                        Item { Layout.fillWidth: true }

                        ToolButton {
                            objectName: "popoverDeleteBtn"
                            icon.source: "qrc:/icons/trash.svg"
                            display: AbstractButton.IconOnly
                            padding: 0
                            icon.width: 18
                            icon.height: 18
                            icon.color: win.popoverConfirmDelete ? "#e05252" : theme.foreground
                            implicitWidth: 26
                            implicitHeight: 26
                            Accessible.name: qsTr("Eliminar resaltado")
                            ToolTip.visible: hovered && !win.popoverConfirmDelete
                            ToolTip.text: qsTr("Eliminar")
                            onClicked: win.popoverConfirmDelete = !win.popoverConfirmDelete
                        }

                        ToolButton {
                            text: "×"
                            implicitWidth: 24
                            implicitHeight: 24
                            Accessible.name: qsTr("Cerrar")
                            onClicked: win.closeAnnotationPopover()
                        }
                    }

                    TextField {
                        id: popoverNoteInput
                        objectName: "popoverNoteInput"
                        Layout.fillWidth: true
                        placeholderText: qsTr("Agregar o editar nota…")
                        topPadding: 6
                        bottomPadding: 6
                        font.pixelSize: 12
                        onAccepted: {
                            backend.updateAnnotation(win.popoverAnnotationId, text, win.popoverColor);
                            win.closeAnnotationPopover();
                        }
                        Keys.onEscapePressed: function(event) {
                            win.closeAnnotationPopover();
                            event.accepted = true;
                        }
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6
                        Button {
                            objectName: "popoverConfirmDeleteBtn"
                            visible: win.popoverConfirmDelete
                            text: qsTr("¿Borrar?")
                            implicitHeight: 28
                            topPadding: 2
                            bottomPadding: 2
                            leftPadding: 10
                            rightPadding: 10
                            font.pixelSize: 11
                            font.bold: true
                            contentItem: Label {
                                text: parent.text
                                color: "#ffffff"
                                font: parent.font
                                horizontalAlignment: Text.AlignHCenter
                                verticalAlignment: Text.AlignVCenter
                            }
                            background: Rectangle {
                                radius: 6
                                color: parent.hovered ? "#c93b3b" : "#d64545"
                            }
                            onClicked: {
                                const targetId = win.popoverAnnotationId;
                                win.closeAnnotationPopover();
                                backend.deleteAnnotation(targetId);
                            }
                        }
                        Button {
                            objectName: "popoverCancelDeleteBtn"
                            visible: win.popoverConfirmDelete
                            text: qsTr("Cancelar")
                            implicitHeight: 28
                            topPadding: 2
                            bottomPadding: 2
                            leftPadding: 10
                            rightPadding: 10
                            font.pixelSize: 11
                            onClicked: win.popoverConfirmDelete = false
                        }
                        Item { Layout.fillWidth: true }
                        Button {
                            objectName: "popoverSaveBtn"
                            visible: !win.popoverConfirmDelete
                            text: qsTr("Guardar")
                            highlighted: true
                            implicitHeight: 28
                            topPadding: 2
                            bottomPadding: 2
                            font.pixelSize: 11
                            onClicked: {
                                backend.updateAnnotation(win.popoverAnnotationId, popoverNoteInput.text, win.popoverColor);
                                win.closeAnnotationPopover();
                            }
                        }
                    }
                }
            }

            Rectangle {
                id: visualModeBanner
                objectName: "visualModeBanner"
                visible: win.visualMode && backend.size > 0
                anchors.bottom: parent.bottom
                anchors.horizontalCenter: parent.horizontalCenter
                anchors.bottomMargin: 10
                z: 10
                radius: 8
                color: theme.colors.lighter_background || theme.background
                border.color: theme.accent
                border.width: 1
                readonly property int maxBannerWidth: Math.max(180, parent.width - 24)
                implicitWidth: Math.min(maxBannerWidth, visualModeRow.implicitWidth + 20)
                implicitHeight: 32
                width: implicitWidth

                RowLayout {
                    id: visualModeRow
                    anchors.fill: parent
                    anchors.leftMargin: 10
                    anchors.rightMargin: 10
                    spacing: 8

                    Label {
                        text: "VISUAL"
                        font.family: "monospace"
                        font.bold: true
                        font.pixelSize: 10
                        color: theme.accent
                    }

                    Label {
                        id: visualModePreview
                        objectName: "visualModePreview"
                        Layout.fillWidth: true
                        Layout.minimumWidth: 0
                        elide: Text.ElideMiddle
                        visible: text.length > 0
                        text: win.visualMode ? win.visualPreviewText() : ""
                        color: theme.foreground
                        opacity: 0.85
                        font.pixelSize: 11
                    }

                    Label {
                        text: qsTr("1–5 color · y · a nota · Esc")
                        color: theme.foreground
                        opacity: 0.65
                        font.pixelSize: 10
                    }
                }
            }
        }

            // Panel lateral de estudio: Notas, Índice (TOC), Buscar (Ctrl+F) y Sync.
            Rectangle {
                id: studyDrawer
                objectName: "studyDrawer"
                visible: (win.studyOpen && !win.focusMode) || (win.focusMode && win.focusRightPeek)
                clip: true
                Layout.fillHeight: true
                Layout.preferredWidth: Math.min(340, Math.max(280, Math.round(win.width * 0.34)))
                color: theme.colors.lighter_background || theme.background
                border.color: theme.colors.selection
                border.width: 1

                HoverHandler {
                    id: studyDrawerHover
                    onHoveredChanged: {
                        if (!win.focusMode)
                            return;
                        if (hovered) {
                            focusRightHideTimer.stop();
                            win.focusRightPeek = true;
                        } else {
                            focusRightHideTimer.restart();
                        }
                    }
                }

                ColumnLayout {
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 8

                    TabBar {
                        id: studyTabs
                        Layout.fillWidth: true
                        clip: true
                        currentIndex: win.studyTab
                        onCurrentIndexChanged: {
                            win.studyTab = currentIndex
                            if (currentIndex === 3) backend.refreshSyncPanel()
                        }

                        TabButton {
                            objectName: "notesTab"
                            text: qsTr("Notas")
                            width: Math.floor(studyTabs.width / 4)
                            leftPadding: 4
                            rightPadding: 4
                            font.pixelSize: 12
                        }
                        TabButton {
                            objectName: "tocTab"
                            text: qsTr("Índice")
                            width: Math.floor(studyTabs.width / 4)
                            leftPadding: 4
                            rightPadding: 4
                            font.pixelSize: 12
                        }
                        TabButton {
                            objectName: "searchTab"
                            text: qsTr("Buscar")
                            width: Math.floor(studyTabs.width / 4)
                            leftPadding: 4
                            rightPadding: 4
                            font.pixelSize: 12
                        }
                        TabButton {
                            objectName: "syncTab"
                            text: qsTr("Sync")
                            width: Math.floor(studyTabs.width / 4)
                            leftPadding: 4
                            rightPadding: 4
                            font.pixelSize: 12
                        }
                    }

                    StackLayout {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        currentIndex: win.studyTab

                        // Tab 0: Notas / Resaltados
                        ColumnLayout {
                            spacing: 6

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 4

                                Repeater {
                                    model: ["yellow", "cyan", "pink", "green", "orange"]
                                    delegate: Rectangle {
                                        required property string modelData
                                        width: 20
                                        height: 20
                                        radius: 10
                                        color: win.annotationColor(modelData, 0.85)
                                        border.width: win.selectedNoteColor === modelData ? 2 : 0
                                        border.color: theme.foreground
                                        Accessible.role: Accessible.Button
                                        Accessible.name: qsTr("Color de nota: %1").arg(modelData)
                                        ToolTip.visible: swatchMouse.containsMouse
                                        ToolTip.delay: 400
                                        ToolTip.text: qsTr("Color: %1").arg(modelData)
                                        MouseArea {
                                            id: swatchMouse
                                            anchors.fill: parent
                                            hoverEnabled: true
                                            cursorShape: Qt.PointingHandCursor
                                            onClicked: win.selectedNoteColor = modelData
                                        }
                                    }
                                }

                                Item { Layout.fillWidth: true }

                                Button {
                                    objectName: "exportNotes"
                                    text: qsTr(".md")
                                    enabled: backend.ready && backend.annotations.length > 0
                                    onClicked: backend.exportAnnotationsMarkdown()
                                }
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 4

                                TextField {
                                    id: noteInput
                                    objectName: "noteInput"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    topInset: 4
                                    bottomInset: 4
                                    topPadding: 10
                                    bottomPadding: 10
                                    placeholderText: qsTr("Nota de página…")
                                    onAccepted: {
                                        const trimmed = text.trim();
                                        if (trimmed.length === 0)
                                            return;
                                        backend.addAnnotationQuote(qsTr("Nota · Pág. %1").arg(backend.page), trimmed, win.selectedNoteColor, backend.page, "");
                                        text = "";
                                    }
                                }

                                Button {
                                    objectName: "addNote"
                                    text: qsTr("Guardar")
                                    enabled: backend.ready && backend.size > 0 && noteInput.text.trim().length > 0
                                    onClicked: {
                                        const trimmed = noteInput.text.trim();
                                        if (trimmed.length === 0)
                                            return;
                                        backend.addAnnotationQuote(qsTr("Nota · Pág. %1").arg(backend.page), trimmed, win.selectedNoteColor, backend.page, "");
                                        noteInput.text = "";
                                    }
                                }
                            }

                            RowLayout {
                                id: notesFilterRow
                                Layout.fillWidth: true
                                spacing: 4
                                readonly property var counts: win.annotationFilterCounts()

                                Repeater {
                                    model: [
                                        { key: "all", name: "notesFilterAll", title: qsTr("Todas") },
                                        { key: "highlights", name: "notesFilterHighlights", title: qsTr("Resaltados") },
                                        { key: "bookmarks", name: "notesFilterBookmarks", title: qsTr("Marcadores") }
                                    ]
                                    delegate: AbstractButton {
                                        id: filterChip
                                        required property var modelData
                                        objectName: modelData.name
                                        readonly property bool selected: win.notesFilter === modelData.key
                                        readonly property int itemCount: notesFilterRow.counts[modelData.key] || 0
                                        Layout.fillWidth: true
                                        Layout.minimumWidth: 0
                                        Layout.preferredHeight: 28
                                        implicitHeight: 28
                                        leftPadding: 4
                                        rightPadding: 4
                                        topPadding: 2
                                        bottomPadding: 2
                                        text: modelData.title + " (" + itemCount + ")"
                                        Accessible.name: text
                                        Accessible.checked: selected
                                        onClicked: win.notesFilter = modelData.key
                                        background: Rectangle {
                                            radius: 14
                                            color: filterChip.selected
                                                   ? theme.accent
                                                   : (filterChip.hovered ? theme.colors.selection : "transparent")
                                            border.width: 1
                                            border.color: filterChip.selected ? theme.accent : theme.colors.selection
                                        }
                                        contentItem: Label {
                                            text: filterChip.text
                                            font.pixelSize: 11
                                            font.bold: filterChip.selected
                                            color: filterChip.selected ? theme.accentForeground : theme.foreground
                                            horizontalAlignment: Text.AlignHCenter
                                            verticalAlignment: Text.AlignVCenter
                                            elide: Text.ElideRight
                                        }
                                    }
                                }
                            }

                            ListView {
                                id: notesList
                                objectName: "notesList"
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                clip: true
                                spacing: 6
                                model: win.filteredAnnotations(win.notesFilter)

                                Label {
                                    anchors.centerIn: parent
                                    width: parent.width - 16
                                    visible: parent.count === 0
                                    text: win.notesFilter === "bookmarks"
                                          ? qsTr("No hay marcadores en este libro.")
                                          : (win.notesFilter === "highlights"
                                             ? qsTr("No hay resaltados ni notas en este libro.")
                                             : qsTr("Todavía no hay notas en este libro.\nEscribí arriba o pedile al agente «subrayá esto»."))
                                    wrapMode: Text.Wrap
                                    horizontalAlignment: Text.AlignHCenter
                                    opacity: 0.65
                                    font.pixelSize: 12
                                }
                                delegate: Rectangle {
                                    id: noteCard
                                    required property var modelData
                                    readonly property bool isEditing: win.editingNoteId.length > 0 && win.editingNoteId === (modelData.id || "")
                                    readonly property bool isNewlyCreated: win.lastCreatedAnnotationId.length > 0 && win.lastCreatedAnnotationId === (modelData.id || "")
                                    width: ListView.view.width
                                    implicitHeight: (isEditing ? editNoteCol.implicitHeight : noteRow.implicitHeight) + 12
                                    radius: 4
                                    color: win.annotationColor((isEditing ? win.editingNoteColor : modelData.color) || "yellow", isNewlyCreated ? 0.24 : 0.14)
                                    border.color: (isEditing || isNewlyCreated || noteMouse.containsMouse)
                                                  ? theme.accent
                                                  : win.annotationColor(modelData.color || "yellow", 0.45)
                                    border.width: isNewlyCreated ? 2 : 1

                                    MouseArea {
                                        id: noteMouse
                                        anchors.fill: parent
                                        visible: !noteCard.isEditing
                                        hoverEnabled: true
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: {
                                            const targetPage = noteCard.modelData.page !== undefined ? Number(noteCard.modelData.page) : 0;
                                            const quote = String(noteCard.modelData.quote || "").trim();
                                            const scrollToQuote = function() {
                                                if (view.showingPdf || quote.length === 0)
                                                    return;
                                                const idx = backend.pageText.toLowerCase().indexOf(quote.toLowerCase());
                                                if (idx >= 0) {
                                                    const r = fragment.positionToRectangle(Math.min(fragment.length, idx));
                                                    const absY = view.pageMargin + reading.y + fragment.y + r.y;
                                                    const target = Math.max(0, Math.min(Math.max(0, view.contentHeight - view.height),
                                                                                        absY - Math.round(view.height * 0.25)));
                                                    view.smoothScrollTo(target);
                                                }
                                            };
                                            if (targetPage > 0 && targetPage !== backend.page) {
                                                const fragIdx = (noteCard.modelData.fragment_idx !== undefined && noteCard.modelData.fragment_idx !== null)
                                                    ? Number(noteCard.modelData.fragment_idx) : -1;
                                                if (fragIdx >= 0 && fragIdx < backend.size) {
                                                    backend.seek(fragIdx);
                                                    if (backend.page !== targetPage)
                                                        backend.goToPage(targetPage);
                                                } else {
                                                    backend.goToPage(targetPage);
                                                }
                                                if (!view.showingPdf && quote.length > 0)
                                                    Qt.callLater(scrollToQuote);
                                            } else {
                                                scrollToQuote();
                                            }
                                            view.forceActiveFocus();
                                        }
                                    }

                                    RowLayout {
                                        id: noteRow
                                        visible: !noteCard.isEditing
                                        anchors.fill: parent
                                        anchors.margins: 6
                                        spacing: 4

                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            spacing: 2
                                            RowLayout {
                                                Layout.fillWidth: true
                                                spacing: 4

                                                IconButton {
                                                    visible: String(noteCard.modelData.source || "").toLowerCase() === "agent"
                                                    glyph: "robot"
                                                    icon.width: 13
                                                    icon.height: 13
                                                    icon.color: theme.accent
                                                    Layout.preferredWidth: 16
                                                    Layout.minimumWidth: 16
                                                    Layout.preferredHeight: 16
                                                    padding: 0
                                                    enabled: false
                                                    opacity: 1
                                                    text: qsTr("Creado por el agente")
                                                }

                                                Label {
                                                    Layout.fillWidth: true
                                                    text: qsTr("Pág. %1 · #%2").arg(noteCard.modelData.page || 1).arg((noteCard.modelData.fragment_idx || 0) + 1)
                                                    font.pixelSize: 11
                                                    color: theme.colors.muted || theme.foreground
                                                }
                                            }
                                            Label {
                                                Layout.fillWidth: true
                                                visible: (noteCard.modelData.note || "").length > 0
                                                text: noteCard.modelData.note || ""
                                                wrapMode: Text.Wrap
                                                font.bold: true
                                            }
                                            Label {
                                                Layout.fillWidth: true
                                                text: noteCard.modelData.quote || ""
                                                maximumLineCount: 2
                                                elide: Text.ElideRight
                                                wrapMode: Text.Wrap
                                                font.pixelSize: 12
                                            }
                                        }

                                        ToolButton {
                                            objectName: "editNoteBtn"
                                            text: "✎"
                                            implicitWidth: 28
                                            implicitHeight: 28
                                            Accessible.name: qsTr("Editar nota")
                                            onClicked: {
                                                win.editingNoteId = noteCard.modelData.id || "";
                                                win.editingNoteText = noteCard.modelData.note || "";
                                                win.editingNoteColor = noteCard.modelData.color || "yellow";
                                                editNoteInput.forceActiveFocus();
                                            }
                                        }

                                        ToolButton {
                                            text: "×"
                                            implicitWidth: 28
                                            implicitHeight: 28
                                            Accessible.name: qsTr("Eliminar nota")
                                            onClicked: {
                                                if (win.editingNoteId === (noteCard.modelData.id || ""))
                                                    win.editingNoteId = "";
                                                backend.deleteAnnotation(noteCard.modelData.id);
                                            }
                                        }
                                    }

                                    ColumnLayout {
                                        id: editNoteCol
                                        visible: noteCard.isEditing
                                        anchors.fill: parent
                                        anchors.margins: 6
                                        spacing: 6

                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 4

                                            Repeater {
                                                model: ["yellow", "cyan", "pink", "green", "orange"]
                                                delegate: Rectangle {
                                                    required property string modelData
                                                    width: 18
                                                    height: 18
                                                    radius: 9
                                                    color: win.annotationColor(modelData, 0.85)
                                                    border.width: win.editingNoteColor === modelData ? 2 : 0
                                                    border.color: theme.foreground
                                                    Accessible.role: Accessible.Button
                                                    Accessible.name: qsTr("Color: %1").arg(modelData)
                                                    MouseArea {
                                                        anchors.fill: parent
                                                        cursorShape: Qt.PointingHandCursor
                                                        onClicked: win.editingNoteColor = modelData
                                                    }
                                                }
                                            }

                                            Item { Layout.fillWidth: true }
                                        }

                                        TextField {
                                            id: editNoteInput
                                            objectName: "editNoteInput"
                                            Layout.fillWidth: true
                                            Layout.minimumWidth: 0
                                            topInset: 4
                                            bottomInset: 4
                                            topPadding: 8
                                            bottomPadding: 8
                                            text: noteCard.isEditing ? win.editingNoteText : ""
                                            placeholderText: qsTr("Editar nota…")
                                            onTextEdited: if (noteCard.isEditing) win.editingNoteText = text
                                            onAccepted: {
                                                backend.updateAnnotation(noteCard.modelData.id, text, win.editingNoteColor);
                                                win.editingNoteId = "";
                                            }
                                            Keys.onEscapePressed: function(event) {
                                                win.editingNoteId = "";
                                                event.accepted = true;
                                            }
                                        }

                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 4

                                            Item { Layout.fillWidth: true }

                                            Button {
                                                objectName: "cancelEditNoteBtn"
                                                text: qsTr("Cancelar")
                                                implicitHeight: 28
                                                topPadding: 2
                                                bottomPadding: 2
                                                font.pixelSize: 11
                                                onClicked: win.editingNoteId = ""
                                            }

                                            Button {
                                                objectName: "saveEditNoteBtn"
                                                text: qsTr("Guardar")
                                                highlighted: true
                                                implicitHeight: 28
                                                topPadding: 2
                                                bottomPadding: 2
                                                font.pixelSize: 11
                                                onClicked: {
                                                    backend.updateAnnotation(noteCard.modelData.id, editNoteInput.text, win.editingNoteColor);
                                                    win.editingNoteId = "";
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }

                        // Tab 1: Índice (TOC)
                        ListView {
                            objectName: "tocList"
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            clip: true
                            spacing: 2
                            model: backend.toc

                            Label {
                                anchors.centerIn: parent
                                width: parent.width - 16
                                visible: parent.count === 0
                                text: qsTr("Este documento no tiene índice de capítulos.")
                                wrapMode: Text.Wrap
                                horizontalAlignment: Text.AlignHCenter
                                opacity: 0.65
                                font.pixelSize: 12
                            }
                            delegate: ItemDelegate {
                                required property var modelData
                                width: ListView.view.width
                                leftPadding: 8 + Math.max(0, (modelData.level || 0)) * 12
                                text: "%1  (p. %2)".arg(modelData.title || "").arg(modelData.page || 1)
                                onClicked: {
                                    backend.goToPage(modelData.page || 1);
                                    view.forceActiveFocus();
                                }
                            }
                        }

                        // Tab 2: Buscar (FTS5)
                        ColumnLayout {
                            spacing: 6

                            Timer {
                                id: searchDebounce
                                interval: 120
                                repeat: false
                                onTriggered: backend.searchBook(searchInput.text)
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 4

                                Button {
                                    id: searchScopeBookBtn
                                    objectName: "searchScopeBook"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    implicitHeight: 30
                                    topPadding: 2
                                    bottomPadding: 2
                                    leftPadding: 8
                                    rightPadding: 8
                                    font.pixelSize: 12
                                    text: qsTr("Libro")
                                    highlighted: !backend.searchAllBooks
                                    onClicked: backend.setSearchAllBooks(false)
                                }

                                Button {
                                    id: searchScopeAllBtn
                                    objectName: "searchScopeAll"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    implicitHeight: 30
                                    topPadding: 2
                                    bottomPadding: 2
                                    leftPadding: 8
                                    rightPadding: 8
                                    font.pixelSize: 12
                                    text: qsTr("Biblioteca")
                                    highlighted: backend.searchAllBooks
                                    onClicked: backend.setSearchAllBooks(true)
                                }
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 4

                                TextField {
                                    id: searchInput
                                    objectName: "searchInput"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    topInset: 4
                                    bottomInset: 4
                                    topPadding: 10
                                    bottomPadding: 10
                                    placeholderText: backend.searchAllBooks
                                        ? qsTr("Buscar en toda la biblioteca…")
                                        : qsTr("Buscar en el libro…")
                                    onAccepted: {
                                        searchDebounce.stop()
                                        backend.searchBook(text)
                                    }
                                    onTextEdited: {
                                        if (text.trim().length === 0) {
                                            searchDebounce.stop()
                                            backend.searchBook("")
                                        } else {
                                            searchDebounce.restart()
                                        }
                                    }
                                }

                                ToolButton {
                                    id: searchClearBtn
                                    objectName: "searchClearBtn"
                                    visible: searchInput.text.length > 0
                                    text: "×"
                                    implicitWidth: 28
                                    implicitHeight: 28
                                    Accessible.name: qsTr("Limpiar búsqueda")
                                    ToolTip.visible: hovered
                                    ToolTip.text: qsTr("Limpiar")
                                    onClicked: {
                                        searchDebounce.stop()
                                        searchInput.text = ""
                                        backend.searchBook("")
                                        searchInput.forceActiveFocus()
                                    }
                                }
                            }

                            ListView {
                                objectName: "searchList"
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                clip: true
                                spacing: 6
                                model: backend.searchResults

                                Label {
                                    anchors.centerIn: parent
                                    width: parent.width - 16
                                    visible: parent.count === 0
                                    text: searchInput.text.trim().length === 0
                                          ? (backend.searchAllBooks
                                             ? qsTr("Escribí una palabra para buscar en toda la biblioteca.")
                                             : qsTr("Escribí una palabra para buscar al instante en el libro."))
                                          : qsTr("Sin coincidencias para «%1».").arg(searchInput.text.trim())
                                    wrapMode: Text.Wrap
                                    horizontalAlignment: Text.AlignHCenter
                                    opacity: 0.65
                                    font.pixelSize: 12
                                }
                                delegate: Rectangle {
                                    required property var modelData
                                    width: ListView.view.width
                                    implicitHeight: hitCol.implicitHeight + 12
                                    radius: 4
                                    color: theme.background
                                    border.color: hitMouse.containsMouse ? theme.accent : theme.colors.selection
                                    border.width: 1

                                    MouseArea {
                                        id: hitMouse
                                        anchors.fill: parent
                                        hoverEnabled: true
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: {
                                            const targetBook = modelData.book_id || "";
                                            const fragIdx = modelData.fragment_idx !== undefined ? modelData.fragment_idx : -1;
                                            const targetPg = modelData.page !== undefined ? modelData.page : -1;
                                            if (backend.searchAllBooks && targetBook.length > 0 && targetBook !== backend.bookId) {
                                                backend.openBookAt(targetBook, fragIdx, targetPg);
                                            } else if (fragIdx >= 0) {
                                                backend.seek(fragIdx);
                                            } else if (targetPg > 0) {
                                                backend.goToPage(targetPg);
                                            }
                                            view.forceActiveFocus();
                                        }
                                    }

                                    ColumnLayout {
                                        id: hitCol
                                        anchors.fill: parent
                                        anchors.margins: 6
                                        spacing: 2
                                        RowLayout {
                                            Layout.fillWidth: true
                                            spacing: 6
                                            Label {
                                                text: qsTr("Página %1").arg(modelData.page || 1)
                                                font.pixelSize: 11
                                                color: theme.accent
                                            }
                                            Item {
                                                visible: backend.searchAllBooks && ((modelData.book_title || modelData.title || modelData.book_id || "").length > 0)
                                                Layout.fillWidth: true
                                                Layout.minimumWidth: 0
                                                implicitHeight: bookBadgeLabel.implicitHeight + 4
                                                Rectangle {
                                                    height: parent.height
                                                    width: Math.min(parent.width, bookBadgeLabel.implicitWidth + 10)
                                                    radius: 3
                                                    color: theme.colors.selection || "#33ffffff"
                                                    Label {
                                                        id: bookBadgeLabel
                                                        objectName: "searchResultBookBadge"
                                                        anchors.verticalCenter: parent.verticalCenter
                                                        anchors.left: parent.left
                                                        anchors.right: parent.right
                                                        anchors.leftMargin: 5
                                                        anchors.rightMargin: 5
                                                        text: modelData.book_title || modelData.title || win.bookTitleById(modelData.book_id)
                                                        font.pixelSize: 10
                                                        color: theme.foreground
                                                        elide: Text.ElideRight
                                                    }
                                                }
                                            }
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            text: win.stripMarks(modelData.snippet || modelData.text || "")
                                            wrapMode: Text.Wrap
                                            maximumLineCount: 3
                                            elide: Text.ElideRight
                                            font.pixelSize: 12
                                        }
                                    }
                                }
                            }
                        }

                        // Tab 3: Dispositivos, Sync, Vista E-Ink y Memoria SSOT
                        ColumnLayout {
                            spacing: 6

                            GridLayout {
                                Layout.fillWidth: true
                                columns: 2
                                columnSpacing: 6
                                rowSpacing: 6

                                Button {
                                    objectName: "einkToggle"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    implicitHeight: 34
                                    leftPadding: 6
                                    rightPadding: 6
                                    font.pixelSize: 12
                                    text: backend.einkMode ? qsTr("E-Ink ✓") : qsTr("E-Ink")
                                    onClicked: backend.toggleEinkMode()
                                }
                                Button {
                                    objectName: "cropToggle"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    implicitHeight: 34
                                    leftPadding: 6
                                    rightPadding: 6
                                    font.pixelSize: 12
                                    text: backend.autocrop ? qsTr("Recorte ✓") : qsTr("Recorte")
                                    onClicked: backend.toggleAutocrop()
                                }
                                Button {
                                    objectName: "sendTabletBtn"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    implicitHeight: 34
                                    leftPadding: 6
                                    rightPadding: 6
                                    font.pixelSize: 12
                                    text: qsTr("→ Tablet")
                                    enabled: backend.ready && backend.bookId.length > 0
                                    onClicked: backend.sendCurrentBookToDevice("tablet")
                                }
                                Button {
                                    objectName: "sendKindleBtn"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    implicitHeight: 34
                                    leftPadding: 6
                                    rightPadding: 6
                                    font.pixelSize: 12
                                    text: qsTr("→ Kindle")
                                    enabled: backend.ready && backend.bookId.length > 0
                                    onClicked: backend.sendCurrentBookToDevice("kindle")
                                }
                                Button {
                                    objectName: "syncNowBtn"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    implicitHeight: 34
                                    leftPadding: 6
                                    rightPadding: 6
                                    font.pixelSize: 12
                                    text: qsTr("Sincronizar")
                                    enabled: backend.ready
                                    onClicked: backend.triggerSync()
                                }
                                Button {
                                    objectName: "jumpBackBtn"
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    implicitHeight: 34
                                    leftPadding: 6
                                    rightPadding: 6
                                    font.pixelSize: 12
                                    text: qsTr("Volver")
                                    enabled: backend.canJumpBack
                                    onClicked: backend.jumpBack()
                                }
                            }

                            Label {
                                Layout.fillWidth: true
                                visible: backend.syncStatus.length > 0
                                text: backend.syncStatus
                                wrapMode: Text.Wrap
                                font.pixelSize: 11
                                color: theme.accent
                            }

                            Label {
                                Layout.fillWidth: true
                                font.pixelSize: 11
                                color: theme.foreground
                                opacity: 0.8
                                text: qsTr("Racha: %1 d · Hoy: %2 min · Libros: %3")
                                    .arg(backend.readingStats.streak_days || 0)
                                    .arg(Math.round((backend.readingStats.today_seconds || 0) / 60))
                                    .arg(backend.readingStats.total_books || 0)
                            }

                            Item {
                                id: streakBar
                                objectName: "streakBar"
                                Layout.fillWidth: true
                                Layout.preferredHeight: 40
                                readonly property var days: win.lastSevenDays()
                                visible: days.length > 0

                                RowLayout {
                                    anchors.fill: parent
                                    spacing: 4

                                    Repeater {
                                        model: streakBar.days
                                        delegate: Item {
                                            required property var modelData
                                            objectName: "streakBarDay"
                                            Layout.fillWidth: true
                                            Layout.fillHeight: true
                                            ToolTip.visible: barMouse.containsMouse
                                            ToolTip.delay: 250
                                            ToolTip.text: qsTr("%1 · %2 min · %3 pág.")
                                                .arg(modelData.date)
                                                .arg(Math.round(modelData.seconds / 60))
                                                .arg(modelData.pages)

                                            ColumnLayout {
                                                anchors.fill: parent
                                                spacing: 2

                                                Item {
                                                    Layout.fillWidth: true
                                                    Layout.fillHeight: true

                                                    Rectangle {
                                                        anchors.bottom: parent.bottom
                                                        anchors.horizontalCenter: parent.horizontalCenter
                                                        width: Math.max(6, parent.width - 4)
                                                        height: modelData.seconds > 0
                                                            ? Math.max(3, Math.round(parent.height * modelData.ratio))
                                                            : 3
                                                        radius: 2
                                                        color: modelData.seconds > 0 ? theme.accent : (theme.colors.selection || "#44ffffff")
                                                        opacity: modelData.seconds > 0 ? 0.9 : 0.65
                                                        border.width: modelData.seconds > 0 ? 0 : 1
                                                        border.color: Qt.rgba(theme.foreground.r, theme.foreground.g, theme.foreground.b, 0.35)
                                                    }
                                                }

                                                Label {
                                                    Layout.fillWidth: true
                                                    horizontalAlignment: Text.AlignHCenter
                                                    text: modelData.dayLabel
                                                    font.pixelSize: 10
                                                    color: theme.foreground
                                                    opacity: 0.85
                                                }
                                            }

                                            MouseArea {
                                                id: barMouse
                                                anchors.fill: parent
                                                hoverEnabled: true
                                            }
                                        }
                                    }
                                }
                            }

                            TextField {
                                id: memoryInput
                                objectName: "memoryInput"
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                topInset: 4
                                bottomInset: 4
                                topPadding: 10
                                bottomPadding: 10
                                placeholderText: qsTr("Buscar memoria SSOT…")
                                onAccepted: backend.searchMemory(text)
                            }

                            ListView {
                                objectName: "memoryList"
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                clip: true
                                spacing: 4
                                model: memoryInput.text.trim().length > 0 ? backend.memoryResults : backend.devices

                                Label {
                                    objectName: "memoryEmptyLabel"
                                    anchors.centerIn: parent
                                    width: parent.width - 16
                                    visible: parent.count === 0
                                    text: memoryInput.text.trim().length > 0
                                          ? qsTr("Sin coincidencias de memoria para «%1».").arg(memoryInput.text.trim())
                                          : qsTr("Sin dispositivos ni resultados de memoria todavía.")
                                    wrapMode: Text.Wrap
                                    horizontalAlignment: Text.AlignHCenter
                                    opacity: 0.65
                                    font.pixelSize: 12
                                }
                                delegate: Rectangle {
                                    required property var modelData
                                    width: ListView.view.width
                                    implicitHeight: syncItemCol.implicitHeight + 10
                                    radius: 4
                                    color: theme.background
                                    border.color: theme.colors.selection
                                    border.width: 1
                                    ColumnLayout {
                                        id: syncItemCol
                                        anchors.fill: parent
                                        anchors.margins: 5
                                        spacing: 2
                                        Label {
                                            Layout.fillWidth: true
                                            text: modelData.scope ? ("[" + modelData.scope + "]") : (modelData.name || modelData.device_id || "")
                                            font.pixelSize: 11
                                            color: theme.accent
                                            elide: Text.ElideRight
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            text: modelData.content ? modelData.content : (qsTr("Pendientes: %1").arg(modelData.pending_queue || 0))
                                            wrapMode: Text.Wrap
                                            maximumLineCount: 3
                                            elide: Text.ElideRight
                                            font.pixelSize: 11
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        Rectangle {
            id: vimCommandBar
            objectName: "vimCommandBar"
            Layout.fillWidth: true
            visible: win.vimCommandOpen
            implicitHeight: vimCmdRow.implicitHeight + 10
            color: theme.colors.lighter_background || theme.background
            border.color: theme.accent
            border.width: 1

            RowLayout {
                id: vimCmdRow
                anchors.fill: parent
                anchors.leftMargin: 10
                anchors.rightMargin: 10
                anchors.topMargin: 4
                anchors.bottomMargin: 4
                spacing: 4

                Label {
                    text: ":"
                    color: theme.accent
                    font.family: "monospace"
                    font.bold: true
                    font.pixelSize: 13
                }

                TextField {
                    id: vimCommandInput
                    objectName: "vimCommandInput"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    placeholderText: qsTr("w | q | wq | número de página")
                    font.family: "monospace"
                    font.pixelSize: 13
                    onAccepted: win.executeVimCommand(text)
                    Keys.onEscapePressed: function(event) {
                        win.closeVimCommandBar(true);
                        event.accepted = true;
                    }
                }
            }
        }

        Rectangle {
            id: questionPanelBar
            Layout.fillWidth: true
            objectName: "questionPanel"
            visible: !win.focusMode || win.focusBottomPeek || question.activeFocus || win.vimCommandOpen
            implicitHeight: questions.implicitHeight + 16
            color: theme.colors.lighter_background || theme.background

            HoverHandler {
                id: questionPanelHover
                onHoveredChanged: {
                    if (!win.focusMode)
                        return;
                    if (hovered) {
                        focusBottomHideTimer.stop();
                        win.focusBottomPeek = true;
                    } else {
                        focusBottomHideTimer.restart();
                    }
                }
            }

            ColumnLayout {
                id: questions
                anchors.fill: parent
                anchors.margins: 8
                spacing: 4

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 4

                    Rectangle {
                        id: vimModeIndicator
                        objectName: "vimModeIndicator"
                        visible: !win.visualMode
                        Layout.alignment: Qt.AlignVCenter
                        implicitWidth: vimModeLabelText.implicitWidth + 14
                        implicitHeight: 24
                        radius: 6
                        color: win.vimCommandOpen
                               ? Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.28)
                               : (win.visualMode
                                  ? Qt.rgba(theme.accent.r, theme.accent.g, theme.accent.b, 0.22)
                                  : (theme.colors.selection || theme.background))
                        border.color: (win.vimCommandOpen || win.visualMode) ? theme.accent : (theme.colors.selection || theme.foreground)
                        border.width: 1

                        Label {
                            id: vimModeLabelText
                            objectName: "vimModeLabelText"
                            anchors.centerIn: parent
                            text: win.vimModeLabel()
                            font.family: "monospace"
                            font.pixelSize: 10
                            font.bold: true
                            color: (win.vimCommandOpen || win.visualMode) ? theme.accent : theme.foreground
                            opacity: (win.vimCommandOpen || win.visualMode) ? 1.0 : 0.78
                        }
                    }

                    TextField {
                        id: question
                        objectName: "question"
                        Layout.fillWidth: true
                        Layout.minimumWidth: 0
                        placeholderText: backend.asking ? qsTr("Pensando…") : qsTr("Escribí una pregunta o comando…")
                        maximumLength: 600
                        onAccepted: {
                            const q = text
                            if (q.trim().length > 0 && !backend.asking) {
                                text = ""
                                backend.ask(q)
                            }
                        }
                    }

                    IconButton {
                        id: conversationButton
                        objectName: "conversation"
                        glyph: "conversation"
                        text: backend.conversationEnabled
                              ? qsTr("Desactivar conversación por voz")
                              : qsTr("Activar conversación por voz")
                        enabled: backend.ready
                        Accessible.checkable: true
                        Accessible.checked: backend.conversationEnabled
                        Accessible.description: backend.conversationEnabled
                                                ? backend.conversationStatus
                                                : qsTr("Decí «ey lux» o «esperá» mientras Lux narra para preguntar por voz.")
                        ToolTip.text: text + (backend.conversationEnabled
                                              ? " · " + backend.conversationStatus : "")
                        background: Rectangle {
                            radius: theme.radius
                            color: backend.conversationEnabled ? theme.accent : "transparent"
                            opacity: conversationButton.down ? 0.75 : 1
                            border.width: conversationButton.visualFocus || conversationButton.hovered ? 1 : 0
                            border.color: theme.foreground
                        }
                        icon.color: backend.conversationEnabled ? theme.accentForeground : theme.foreground
                        onClicked: backend.toggleConversation()
                    }

                    IconButton {
                        objectName: "record"
                        glyph: backend.recording ? "stop" : "mic"
                        text: backend.recording ? qsTr("Detener micrófono") : qsTr("Grabar pregunta")
                        enabled: backend.ready
                        onClicked: backend.recording ? backend.stopRecording() : backend.startRecording()
                    }

                    IconButton {
                        objectName: "send"
                        glyph: "send"
                        text: qsTr("Preguntar")
                        enabled: backend.ready && !backend.asking && question.text.trim().length > 0
                        onClicked: {
                            const q = question.text
                            question.text = ""
                            backend.ask(q)
                        }
                    }

                    IconButton {
                        objectName: "listenInBar"
                        visible: win.barControlsAvailable && backend.ready
                        glyph: "minimize"
                        text: qsTr("Escuchar desde la barra (Ctrl+M)")
                        onClicked: win.hide()
                    }

                    IconButton {
                        objectName: "settings"
                        glyph: "settings"
                        text: qsTr("Configuración")
                        onClicked: settingsDialog.open()
                    }

                    IconButton {
                        objectName: "saveNarration"
                        visible: backend.format === "pdf" || backend.format === "epub"
                        enabled: backend.ready && backend.size > 0 && !backend.narrationSaved
                        glyph: backend.savingNarration ? "stop" : backend.narrationSaved ? "saved" : "save-audio"
                        text: backend.savingNarration
                              ? qsTr("Cancelar guardado (%1 de %2)").arg(backend.narrationProgress).arg(backend.size)
                              : backend.narrationSaved ? qsTr("Narración guardada") : qsTr("Guardar narración")
                        onClicked: backend.toggleSaveNarration()
                    }
                }

                Timer {
                    id: highlightPulseTimer
                    interval: 2200
                    repeat: false
                    onTriggered: win.lastCreatedAnnotationId = ""
                }

                Connections {
                    target: backend
                    function onTranscriptChanged() {
                        if (backend.transcript.length > 0)
                            question.text = backend.transcript
                    }
                    function onHighlightChanged() {
                        win.refreshHighlightGeometry()
                        if (backend.followReader) win.centerHighlight()
                    }
                    function onFollowReaderChanged() {
                        win.refreshHighlightGeometry()
                        if (backend.followReader) win.centerHighlight()
                    }
                    function onPageWordsChanged() {
                        win.refreshHighlightGeometry()
                    }
                    function onAnnotationsChanged() {
                        const items = backend.annotations || [];
                        const prevIds = win.knownAnnotationIds || [];
                        const nextIds = [];
                        for (let i = 0; i < items.length; ++i) {
                            if (items[i] && items[i].id)
                                nextIds.push(String(items[i].id));
                        }
                        if (prevIds.length >= 0 && nextIds.length === prevIds.length + 1) {
                            for (let i = 0; i < nextIds.length; ++i) {
                                if (prevIds.indexOf(nextIds[i]) === -1) {
                                    win.lastCreatedAnnotationId = nextIds[i];
                                    highlightPulseTimer.restart();
                                    if (win.studyOpen && win.studyTab === 0) {
                                        const visibleList = win.filteredAnnotations(win.notesFilter);
                                        for (let j = 0; j < visibleList.length; ++j) {
                                            if (visibleList[j] && String(visibleList[j].id || "") === nextIds[i]) {
                                                notesList.positionViewAtIndex(j, ListView.Contain);
                                                break;
                                            }
                                        }
                                    }
                                    break;
                                }
                            }
                        }
                        win.knownAnnotationIds = nextIds;

                        if (win.editingNoteId.length > 0) {
                            if (nextIds.indexOf(win.editingNoteId) === -1)
                                win.editingNoteId = "";
                        }
                        if (win.popoverAnnotationId.length > 0 && nextIds.indexOf(win.popoverAnnotationId) === -1) {
                            win.closeAnnotationPopover();
                        }
                        win.refreshHighlightGeometry();
                    }
                    function onBookIdChanged() {
                        win.editingNoteId = ""
                        win.lastCreatedAnnotationId = ""
                        win.knownAnnotationIds = []
                        win.closeAnnotationPopover()
                        win.visualMode = false
                        win.vimCommandOpen = false
                        win.vimGPending = false
                        win.searchHitIndex = -1
                        win.vimWordAnchor = -1
                        win.vimWordCursor = -1
                        view.pendingScrollToBottom = false
                        win.closeSelectionBar(true)
                        if (!backend.searchAllBooks) {
                            searchInput.text = ""
                            backend.searchBook("")
                        }
                    }
                    function onPageChanged() {
                        win.closeSelectionBar(true)
                        win.closeAnnotationPopover()
                        if (view.pendingScrollToBottom) {
                            Qt.callLater(function() {
                                view.contentY = Math.max(0, view.contentHeight - view.height);
                                view.pendingScrollToBottom = false;
                            });
                        } else {
                            view.contentY = 0;
                        }
                        win.refreshHighlightGeometry()
                    }
                    function onActiveFragmentRangeChanged() {
                        Qt.callLater(win.scrollToActiveFragment)
                    }
                    function onSpreadModeChanged() {
                        win.pdfSelectedRects = [];
                        win.pdfSelectedNormRects = [];
                        win.pdfSelectedPage = 0;
                        win.closeAnnotationPopover();
                        win.refreshHighlightGeometry();
                        if (view.showingPdf) {
                            const leftPg = (view.showingSpread && view.spreadRightPage > 0) ? view.spreadLeftPage : backend.page;
                            backend.ensurePageWords(leftPg);
                            if (view.showingSpread && view.spreadRightPage > 0)
                                backend.ensurePageWords(view.spreadRightPage);
                        }
                        if (commandPaletteDialog.opened) win.rebuildCommandCache()
                    }
                    function onSearchRequested(query) {
                        win.studyOpen = true
                        win.studyTab = 2
                        searchInput.text = query
                    }
                    function onLibraryChanged() {
                        if (commandPaletteDialog.opened) win.rebuildCommandCache()
                    }
                    function onTocChanged() {
                        if (commandPaletteDialog.opened) win.rebuildCommandCache()
                    }
                    function onTextViewChanged() {
                        if (commandPaletteDialog.opened) win.rebuildCommandCache()
                    }
                }

                Label {
                    id: commandFeedback
                    objectName: "commandFeedback"
                    Layout.fillWidth: true
                    visible: backend.commandFeedback.length > 0
                    text: backend.commandFeedback
                    wrapMode: Text.Wrap
                    color: theme.colors.muted || theme.foreground
                    Accessible.name: qsTr("Resultado del comando de voz")
                }

                RowLayout {
                    Layout.fillWidth: true
                    visible: answer.text.length > 0
                    spacing: 6

                    IconButton {
                        objectName: "agentAnswerIcon"
                        glyph: "robot"
                        icon.width: 18
                        icon.height: 18
                        icon.color: theme.accent
                        Layout.preferredWidth: 22
                        Layout.minimumWidth: 22
                        Layout.preferredHeight: 22
                        Layout.alignment: Qt.AlignTop
                        padding: 0
                        enabled: false
                        opacity: 1
                        text: qsTr("Respuesta del agente")
                    }

                    ScrollView {
                        Layout.fillWidth: true
                        Layout.preferredHeight: Math.min(answer.implicitHeight, 96)
                        contentWidth: availableWidth
                        ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

                        Label {
                            id: answer
                            objectName: "answer"
                            width: parent.width
                            text: backend.answer
                            wrapMode: Text.Wrap
                        }
                    }

                    ToolButton {
                        objectName: "dismissAnswer"
                        text: "×"
                        Layout.alignment: Qt.AlignTop
                        Accessible.name: qsTr("Cerrar respuesta")
                        onClicked: backend.clearAnswer()
                    }
                }
            }
        }

        // Una failure se muestra en la ventana, y siempre se puede cerrar.
        Rectangle {
            Layout.fillWidth: true
            visible: backend.error.length > 0 && !settingsDialog.opened
            implicitHeight: errorRow.implicitHeight + 12
            color: theme.colors.red || "#f7768e"

            RowLayout {
                id: errorRow
                anchors.fill: parent
                anchors.leftMargin: 12
                anchors.rightMargin: 6
                spacing: 8

                Label {
                    id: errorLabel
                    objectName: "error"
                    Layout.fillWidth: true
                    text: backend.error
                    wrapMode: Text.Wrap
                    color: theme.background
                }

                ToolButton {
                    objectName: "dismissError"
                    text: "×"
                    Accessible.name: qsTr("Cerrar aviso")
                    contentItem: Label {
                        text: "×"
                        color: theme.background
                        font.pixelSize: 16
                        horizontalAlignment: Text.AlignHCenter
                        verticalAlignment: Text.AlignVCenter
                    }
                    onClicked: backend.clearError()
                }
            }
        }
    }

    Dialog {
        id: settingsDialog
        objectName: "settingsDialog"
        title: qsTr("Configuración")
        anchors.centerIn: Overlay.overlay
        width: Math.min(460, win.width - 32)
        modal: true
        focus: true
        topPadding: 16
        bottomPadding: 12
        leftPadding: 20
        rightPadding: 20
        Material.elevation: 8
        background: Rectangle {
            color: theme.background
            border.color: theme.colors.selection
            border.width: 1
            radius: theme.radius
        }
        Overlay.modal: Rectangle { color: "#80000000" }
        footer: DialogButtonBox {
            background: Item {}
            Button {
                text: qsTr("Cerrar")
                DialogButtonBox.buttonRole: DialogButtonBox.RejectRole
            }
        }

        contentItem: ScrollView {
            implicitHeight: Math.min(settingsContents.implicitHeight, Math.max(100, win.height - 160))
            contentWidth: availableWidth
            clip: true
            background: null
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            ColumnLayout {
                id: settingsContents
                width: settingsDialog.availableWidth
                spacing: 8

                Label { text: qsTr("Proveedor de respuestas") }

                ComboBox {
                    objectName: "provider"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Proveedor de respuestas")
                    model: [
                        { text: qsTr("Modo de prueba"), value: "mock" },
                        { text: qsTr("Ollama (local)"), value: "ollama" },
                        { text: qsTr("Gemini (API)"), value: "gemini" },
                        { text: qsTr("OpenAI-compatible"), value: "openai_compat" },
                        { text: qsTr("CLI local (opcional)"), value: "local_cli" },
                        { text: qsTr("OpenAI API"), value: "api" },
                        { text: qsTr("ChatGPT"), value: "chatgpt" }
                    ]
                    textRole: "text"
                    valueRole: "value"
                    currentIndex: model.findIndex(option => option.value === backend.provider)
                    onActivated: backend.setProvider(model[index].value)
                }

                Label {
                    visible: backend.provider !== "mock"
                    text: qsTr("Modelo")
                }

                RowLayout {
                    visible: backend.provider !== "mock"
                    Layout.fillWidth: true

                    ComboBox {
                        objectName: "modelSelector"
                        Layout.fillWidth: true
                        Layout.minimumWidth: 0
                        Accessible.name: qsTr("Modelo")
                        readonly property var availableModels: {
                            const models = Array.from(backend.models);
                            if (backend.selectedModel && !models.includes(backend.selectedModel))
                                models.unshift(backend.selectedModel);
                            return models;
                        }
                        model: [qsTr("Automático")].concat(availableModels)
                        currentIndex: availableModels.indexOf(backend.selectedModel) + 1
                        onActivated: backend.setSelectedModel(index === 0 ? "" : availableModels[index - 1])
                    }

                    Button {
                        text: qsTr("Cargar modelos")
                        enabled: backend.ready
                        onClicked: backend.refreshModels()
                    }
                }

                Label {
                    visible: backend.provider === "chatgpt"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: backend.accountStatus
                    wrapMode: Text.Wrap
                }

                RowLayout {
                    visible: backend.provider === "chatgpt"

                    Button {
                        objectName: "connect"
                        text: qsTr("Conectar ChatGPT")
                        enabled: backend.ready
                        onClicked: backend.connectChatGPT()
                    }

                    Button {
                        objectName: "disconnect"
                        text: qsTr("Desconectar")
                        enabled: backend.ready
                        onClicked: backend.disconnectChatGPT()
                    }
                }

                Rectangle {
                    Layout.fillWidth: true
                    visible: backend.error.length > 0
                    implicitHeight: settingsErrorRow.implicitHeight + 12
                    radius: theme.radius
                    color: theme.colors.red || "#f7768e"

                    RowLayout {
                        id: settingsErrorRow
                        anchors.fill: parent
                        anchors.leftMargin: 12
                        anchors.rightMargin: 6
                        spacing: 8

                        Label {
                            id: settingsErrorLabel
                            objectName: "settingsError"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: backend.error
                            wrapMode: Text.Wrap
                            color: theme.background
                        }

                        ToolButton {
                            objectName: "dismissSettingsError"
                            text: "×"
                            Accessible.name: qsTr("Cerrar aviso")
                            contentItem: Label {
                                text: "×"
                                color: theme.background
                                font.pixelSize: 16
                                horizontalAlignment: Text.AlignHCenter
                                verticalAlignment: Text.AlignVCenter
                            }
                            onClicked: backend.clearError()
                        }
                    }
                }

                Label { text: qsTr("Tema de lectura") }

                ComboBox {
                    objectName: "readingThemeSelector"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Tema de lectura")
                    model: [
                        { text: qsTr("Oscuro"), value: "dark" },
                        { text: qsTr("Sepia"), value: "sepia" },
                        { text: qsTr("Papel"), value: "paper" }
                    ]
                    textRole: "text"
                    valueRole: "value"
                    currentIndex: model.findIndex(option => option.value === backend.readingTheme)
                    onActivated: backend.setReadingTheme(model[index].value)
                }

                Label { text: qsTr("Tamaño de letra (%1 px)").arg(backend.readingFontSize) }

                Slider {
                    objectName: "readingFontSizeSlider"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Tamaño de letra")
                    from: 18
                    to: 36
                    stepSize: 1
                    snapMode: Slider.SnapAlways
                    value: backend.readingFontSize
                    onMoved: backend.setReadingFontSize(Math.round(value))
                }

                Label { text: qsTr("Interlineado (%1)").arg(backend.readingLineHeight.toFixed(2)) }

                Slider {
                    objectName: "readingLineHeightSlider"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Interlineado")
                    from: 1.15
                    to: 1.85
                    stepSize: 0.05
                    snapMode: Slider.SnapAlways
                    value: backend.readingLineHeight
                    onMoved: backend.setReadingLineHeight(value)
                }

                Label { text: qsTr("Fuente de lectura") }

                ComboBox {
                    objectName: "readingFontFamilySelector"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Fuente de lectura")
                    model: [
                        { text: qsTr("Sans"), value: "sans" },
                        { text: qsTr("Serif"), value: "serif" },
                        { text: qsTr("Monoespaciada"), value: "mono" }
                    ]
                    textRole: "text"
                    valueRole: "value"
                    currentIndex: model.findIndex(option => option.value === backend.readingFontFamily)
                    onActivated: backend.setReadingFontFamily(model[index].value)
                }

                Label { text: qsTr("Ancho de lectura (%1 ch)").arg(backend.readingWidthCh) }

                ComboBox {
                    objectName: "readingWidthSelector"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Ancho de lectura")
                    model: [
                        { text: qsTr("Estrecho (54 ch)"), value: 54 },
                        { text: qsTr("Medio (64 ch)"), value: 64 },
                        { text: qsTr("Amplio (78 ch)"), value: 78 }
                    ]
                    textRole: "text"
                    valueRole: "value"
                    currentIndex: {
                        let best = 1;
                        let diff = 999;
                        for (let i = 0; i < model.length; ++i) {
                            const d = Math.abs(model[i].value - backend.readingWidthCh);
                            if (d < diff) { diff = d; best = i; }
                        }
                        return best;
                    }
                    onActivated: backend.setReadingWidthCh(model[index].value)
                }

                Label { text: qsTr("Alineación de lectura") }

                ComboBox {
                    objectName: "readingAlignSelector"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Alineación de lectura")
                    model: [
                        { text: qsTr("Izquierda"), value: "left" },
                        { text: qsTr("Justificado"), value: "justify" }
                    ]
                    textRole: "text"
                    valueRole: "value"
                    currentIndex: model.findIndex(option => option.value === backend.readingAlign)
                    onActivated: backend.setReadingAlign(model[index].value)
                }

                Label { text: qsTr("Velocidad de lectura") }

                ComboBox {
                    objectName: "playbackSpeed"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Velocidad de lectura")
                    readonly property var speeds: [0.75, 1.0, 1.25, 1.5, 1.75, 2.0]
                    model: speeds.map(s => s.toFixed(s % 0.5 === 0 ? 1 : 2) + "×")
                    currentIndex: {
                        let best = 1;
                        let diff = 99;
                        for (let i = 0; i < speeds.length; ++i) {
                            const d = Math.abs(speeds[i] - backend.playbackSpeed);
                            if (d < diff) { diff = d; best = i; }
                        }
                        return best;
                    }
                    onActivated: backend.setPlaybackSpeed(speeds[index])
                }

                Label { text: qsTr("Voz de lectura") }

                ComboBox {
                    objectName: "voiceMode"
                    Layout.fillWidth: true
                    Accessible.name: qsTr("Voz de lectura")
                    model: [qsTr("Offline · Voz local"), qsTr("Online · Elena (voz de IA)")]
                    currentIndex: backend.voiceMode === "cloud" ? 1 : 0
                    onActivated: backend.setVoiceMode(index === 1 ? "cloud" : "local")
                }

                Label {
                    visible: backend.voiceMode === "cloud"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    wrapMode: Text.Wrap
                    text: qsTr("Al reproducir, Lux envía texto a Azure Speech y prepara el resto del libro, incluso en pausa. Requiere una clave y puede generar cargos.")
                }

                Rectangle {
                    Layout.fillWidth: true
                    Layout.topMargin: 4
                    height: 1
                    color: theme.colors.selection
                }

                Label {
                    text: qsTr("Respaldo y restauración")
                    font.bold: true
                }

                TextField {
                    id: backupPathInput
                    objectName: "backupPathInput"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    placeholderText: qsTr("Ruta del archivo .zip (ej. ~/lumbre-backup.zip)")
                    Accessible.name: qsTr("Ruta de respaldo ZIP")
                }

                CheckBox {
                    id: backupIncludeBooks
                    objectName: "backupIncludeBooks"
                    text: qsTr("Incluir libros (PDF/EPUB)")
                    checked: false
                }

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 8

                    Button {
                        objectName: "downloadBackupBtn"
                        Layout.fillWidth: true
                        text: qsTr("Descargar respaldo")
                        enabled: backend.ready && !backend.backupBusy
                        onClicked: backend.downloadBackup(backupPathInput.text, backupIncludeBooks.checked)
                    }

                    Button {
                        objectName: "restoreBackupBtn"
                        Layout.fillWidth: true
                        text: qsTr("Restaurar respaldo")
                        enabled: backend.ready && !backend.backupBusy
                        onClicked: restoreConfirmDialog.open()
                    }
                }

                Label {
                    objectName: "backupStatusLabel"
                    visible: backend.backupStatus.length > 0
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: backend.backupStatus
                    wrapMode: Text.Wrap
                    font.pixelSize: 12
                    color: backend.backupError ? (theme.colors.red || "#f7768e") : theme.accent
                }
            }
        }
    }

    Dialog {
        id: restoreConfirmDialog
        objectName: "restoreConfirmDialog"
        title: qsTr("Confirmar restauración")
        anchors.centerIn: Overlay.overlay
        width: Math.min(380, win.width - 48)
        modal: true
        focus: true
        topPadding: 16
        bottomPadding: 12
        leftPadding: 20
        rightPadding: 20
        Material.elevation: 8
        background: Rectangle {
            color: theme.background
            border.color: theme.colors.selection
            border.width: 1
            radius: theme.radius
        }
        Overlay.modal: Rectangle { color: "#80000000" }
        contentItem: Label {
            text: qsTr("Restaurar este respaldo sobrescribirá la base de datos local, la memoria y los cuadernos. ¿Querés continuar?")
            wrapMode: Text.Wrap
            color: theme.foreground
            font.pixelSize: 13
        }
        footer: DialogButtonBox {
            background: Item {}
            Button {
                objectName: "restoreCancelBtn"
                text: qsTr("Cancelar")
                DialogButtonBox.buttonRole: DialogButtonBox.RejectRole
                onClicked: restoreConfirmDialog.close()
            }
            Button {
                objectName: "restoreConfirmBtn"
                text: qsTr("Restaurar")
                DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole
                onClicked: {
                    restoreConfirmDialog.close();
                    backend.restoreBackup(backupPathInput.text);
                }
            }
        }
    }

    Dialog {
        id: goToPageDialog
        objectName: "goToPageDialog"
        title: qsTr("Ir a página")
        anchors.centerIn: Overlay.overlay
        width: 280
        modal: true
        focus: true
        topPadding: 16
        bottomPadding: 12
        leftPadding: 20
        rightPadding: 20
        Material.elevation: 8
        background: Rectangle {
            color: theme.background
            border.color: theme.colors.selection
            border.width: 1
            radius: theme.radius
        }
        Overlay.modal: Rectangle { color: "#80000000" }
        footer: DialogButtonBox {
            background: Item {}
            Button {
                text: qsTr("Cancelar")
                DialogButtonBox.buttonRole: DialogButtonBox.RejectRole
            }
            Button {
                text: qsTr("Ir")
                DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole
                onClicked: {
                    const target = parseInt(goToPageInput.text, 10);
                    if (!isNaN(target))
                        backend.goToPage(target);
                    goToPageDialog.close();
                }
            }
        }

        contentItem: TextField {
            id: goToPageInput
            objectName: "goToPageInput"
            inputMethodHints: Qt.ImhDigitsOnly
            placeholderText: qsTr("Página 1–%1").arg(backend.pages)
            Keys.onEscapePressed: function(event) {
                goToPageDialog.close();
                event.accepted = true;
            }
            onAccepted: {
                const target = parseInt(text, 10);
                if (!isNaN(target))
                    backend.goToPage(target);
                goToPageDialog.close();
            }
        }
        onOpened: {
            goToPageInput.forceActiveFocus();
            goToPageInput.selectAll();
        }
        onClosed: {
            if (win.commandStealsFocus) {
                win.commandStealsFocus = false;
                return;
            }
            const target = win.priorFocusItem;
            win.priorFocusItem = null;
            if (target && target.visible)
                target.forceActiveFocus();
            else
                view.forceActiveFocus();
        }
    }

    Dialog {
        id: commandPaletteDialog
        objectName: "commandPaletteDialog"
        title: qsTr("Comandos")
        anchors.centerIn: Overlay.overlay
        width: Math.min(480, win.width - 32)
        modal: true
        focus: true
        topPadding: 16
        bottomPadding: 12
        leftPadding: 20
        rightPadding: 20
        Material.elevation: 8
        background: Rectangle {
            color: theme.background
            border.color: theme.colors.selection
            border.width: 1
            radius: theme.radius
        }
        Overlay.modal: Rectangle { color: "#80000000" }
        onOpened: win.rebuildCommandCache()
        onClosed: {
            if (win.commandStealsFocus) {
                win.commandStealsFocus = false;
                return;
            }
            const target = win.priorFocusItem;
            win.priorFocusItem = null;
            if (target && target.visible)
                target.forceActiveFocus();
            else
                view.forceActiveFocus();
        }

        contentItem: ColumnLayout {
            spacing: 8

            TextField {
                id: commandPaletteInput
                objectName: "commandPaletteInput"
                Layout.fillWidth: true
                placeholderText: qsTr("Buscar libro, capítulo o comando…")
                onTextChanged: commandPaletteList.currentIndex = 0
                Keys.onEscapePressed: function(event) {
                    commandPaletteDialog.close();
                    event.accepted = true;
                }
                Keys.onDownPressed: function(event) {
                    if (commandPaletteList.count > 0) {
                        commandPaletteList.currentIndex = Math.min(commandPaletteList.count - 1, commandPaletteList.currentIndex + 1);
                        commandPaletteList.positionViewAtIndex(commandPaletteList.currentIndex, ListView.Contain);
                    }
                    event.accepted = true;
                }
                Keys.onUpPressed: function(event) {
                    if (commandPaletteList.count > 0) {
                        commandPaletteList.currentIndex = Math.max(0, commandPaletteList.currentIndex - 1);
                        commandPaletteList.positionViewAtIndex(commandPaletteList.currentIndex, ListView.Contain);
                    }
                    event.accepted = true;
                }
                onAccepted: {
                    const items = commandPaletteList.model || [];
                    const idx = commandPaletteList.currentIndex;
                    if (idx >= 0 && idx < items.length && items[idx] && items[idx].run) {
                        const action = items[idx].run;
                        if (items[idx].stealsFocus)
                            win.commandStealsFocus = true;
                        commandPaletteDialog.close();
                        action();
                    }
                }
            }

            ListView {
                id: commandPaletteList
                objectName: "commandPaletteList"
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(300, Math.max(44, contentHeight))
                clip: true
                spacing: 2
                model: commandPaletteDialog.opened ? win.filteredCommands(commandPaletteInput.text) : []
                delegate: ItemDelegate {
                    id: cmdDelegate
                    required property var modelData
                    required property int index
                    width: ListView.view ? ListView.view.width : 0
                    highlighted: ListView.isCurrentItem
                    onClicked: {
                        if (modelData && modelData.run) {
                            const action = modelData.run;
                            if (modelData.stealsFocus)
                                win.commandStealsFocus = true;
                            commandPaletteDialog.close();
                            action();
                        }
                    }
                    contentItem: RowLayout {
                        spacing: 8
                        Label {
                            Layout.fillWidth: true
                            text: cmdDelegate.modelData.label
                            elide: Text.ElideRight
                            color: cmdDelegate.highlighted ? theme.accentForeground : theme.foreground
                        }
                        Label {
                            visible: (cmdDelegate.modelData.hint || "").length > 0
                            text: cmdDelegate.modelData.hint || ""
                            font.pixelSize: 11
                            opacity: 0.7
                            color: cmdDelegate.highlighted ? theme.accentForeground : (theme.colors.muted || theme.foreground)
                        }
                    }
                    background: Rectangle {
                        radius: theme.radius
                        color: cmdDelegate.highlighted ? theme.accent : (cmdDelegate.hovered ? (theme.colors.selection || "#20ffffff") : "transparent")
                    }
                }
            }
        }
    }

    Dialog {
        id: libraryDialog
        objectName: "libraryDialog"
        title: qsTr("Biblioteca")
        anchors.centerIn: Overlay.overlay
        width: Math.min(780, win.width - 32)
        height: Math.min(560, win.height - 48)
        modal: true
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        topPadding: 14
        bottomPadding: 12
        leftPadding: 18
        rightPadding: 18
        Material.elevation: 8
        background: Rectangle {
            color: theme.background
            border.color: theme.colors.selection
            border.width: 1
            radius: theme.radius
        }
        Overlay.modal: Rectangle { color: "#80000000" }
        onClosed: {
            if (win.commandStealsFocus) {
                win.commandStealsFocus = false;
                return;
            }
            const target = win.priorFocusItem;
            win.priorFocusItem = null;
            if (target && target.visible)
                target.forceActiveFocus();
            else
                view.forceActiveFocus();
        }

        contentItem: ColumnLayout {
            spacing: 10

            RowLayout {
                Layout.fillWidth: true
                spacing: 8

                TextField {
                    id: libraryFilterInput
                    objectName: "libraryFilterInput"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    placeholderText: qsTr("Filtrar por título o formato…")
                    Keys.onEscapePressed: function(event) {
                        libraryDialog.close();
                        event.accepted = true;
                    }
                    onAccepted: {
                        const list = libraryGrid.model || [];
                        if (list.length > 0 && list[0] && list[0].id) {
                            const targetId = String(list[0].id);
                            backend.openBook(targetId);
                            libraryDialog.close();
                        }
                    }
                }

                Button {
                    objectName: "libraryImportBtn"
                    text: qsTr("Importar")
                    enabled: backend.ready
                    onClicked: {
                        libraryDialog.close();
                        backend.importBook();
                    }
                }
            }

            GridView {
                id: libraryGrid
                objectName: "libraryGrid"
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                readonly property int columnsCount: Math.max(2, Math.floor(width / 156))
                cellWidth: Math.floor(width / columnsCount)
                cellHeight: 236
                model: libraryDialog.opened ? win.filteredLibrary(libraryFilterInput.text) : []

                Label {
                    anchors.centerIn: parent
                    width: parent.width - 24
                    visible: parent.count === 0
                    text: libraryFilterInput.text.trim().length === 0
                          ? qsTr("La biblioteca está vacía. Importá un PDF o EPUB para empezar.")
                          : qsTr("Sin libros que coincidan con «%1».").arg(libraryFilterInput.text.trim())
                    wrapMode: Text.Wrap
                    horizontalAlignment: Text.AlignHCenter
                    opacity: 0.65
                }

                delegate: Item {
                    id: cardItem
                    required property var modelData
                    width: libraryGrid.cellWidth
                    height: libraryGrid.cellHeight

                    readonly property bool isCurrent: modelData.id === backend.bookId
                    readonly property real progressRatio: {
                        if (modelData.percent !== undefined && !isNaN(modelData.percent))
                            return Math.max(0, Math.min(1, Number(modelData.percent) / 100.0));
                        return 0;
                    }
                    readonly property string formatLabel: String(modelData.kind || "BOOK").toUpperCase()
                    readonly property string coverUrl: modelData.cover_url ? String(modelData.cover_url) : ""

                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: 6
                        radius: theme.radius
                        color: theme.colors.lighter_background || theme.background
                        border.width: cardMouse.containsMouse || cardItem.isCurrent ? 2 : 1
                        border.color: (cardMouse.containsMouse || cardItem.isCurrent) ? theme.accent : theme.colors.selection
                        clip: true

                        ColumnLayout {
                            anchors.fill: parent
                            spacing: 0

                            Item {
                                Layout.fillWidth: true
                                Layout.fillHeight: true

                                Rectangle {
                                    anchors.fill: parent
                                    visible: coverImg.status !== Image.Ready
                                    color: theme.colors.selection || "#2a2e38"

                                    ColumnLayout {
                                        anchors.fill: parent
                                        anchors.margins: 10
                                        spacing: 6

                                        Item { Layout.fillHeight: true }
                                        Label {
                                            Layout.fillWidth: true
                                            text: cardItem.modelData.title || cardItem.modelData.id || ""
                                            wrapMode: Text.Wrap
                                            maximumLineCount: 4
                                            elide: Text.ElideRight
                                            horizontalAlignment: Text.AlignHCenter
                                            font.pixelSize: 13
                                            font.bold: true
                                            color: theme.foreground
                                        }
                                        Item { Layout.fillHeight: true }
                                    }
                                }

                                Image {
                                    id: coverImg
                                    anchors.fill: parent
                                    asynchronous: true
                                    cache: true
                                    fillMode: Image.PreserveAspectCrop
                                    source: cardItem.coverUrl
                                    visible: status === Image.Ready
                                }

                                Rectangle {
                                    anchors.top: parent.top
                                    anchors.right: parent.right
                                    anchors.margins: 6
                                    radius: 3
                                    implicitWidth: formatBadgeText.implicitWidth + 8
                                    implicitHeight: formatBadgeText.implicitHeight + 2
                                    color: Qt.rgba(theme.background.r, theme.background.g, theme.background.b, 0.85)
                                    border.color: theme.colors.selection
                                    border.width: 1

                                    Label {
                                        id: formatBadgeText
                                        anchors.centerIn: parent
                                        text: cardItem.formatLabel
                                        font.pixelSize: 9
                                        font.bold: true
                                        color: theme.accent
                                    }
                                }
                            }

                            Rectangle {
                                Layout.fillWidth: true
                                Layout.preferredHeight: 3
                                color: theme.colors.selection
                                Rectangle {
                                    height: parent.height
                                    width: parent.width * cardItem.progressRatio
                                    color: theme.accent
                                }
                            }

                            ColumnLayout {
                                Layout.fillWidth: true
                                Layout.margins: 8
                                spacing: 2

                                Label {
                                    Layout.fillWidth: true
                                    text: cardItem.modelData.title || cardItem.modelData.id || ""
                                    font.pixelSize: 12
                                    font.bold: cardItem.isCurrent
                                    color: theme.foreground
                                    elide: Text.ElideRight
                                    maximumLineCount: 1
                                }

                                Label {
                                    Layout.fillWidth: true
                                    font.pixelSize: 10
                                    color: theme.colors.muted || theme.foreground
                                    opacity: 0.78
                                    elide: Text.ElideRight
                                    text: {
                                        const parts = [];
                                        if (cardItem.modelData.pages && cardItem.modelData.pages > 0)
                                            parts.push(qsTr("%1 pág.").arg(cardItem.modelData.pages));
                                        const pct = Math.round(cardItem.progressRatio * 100);
                                        if (pct > 0)
                                            parts.push(pct + "%");
                                        return parts.length > 0 ? parts.join(" · ") : qsTr("Sin iniciar");
                                    }
                                }
                            }
                        }

                        MouseArea {
                            id: cardMouse
                            z: 10
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: {
                                const targetId = String(cardItem.modelData.id || "");
                                if (targetId.length > 0)
                                    backend.openBook(targetId);
                                libraryDialog.close();
                            }
                        }
                    }
                }
            }
        }
    }

    Popup {
        id: help
        objectName: "help"
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        padding: 24
        background: Rectangle {
            color: theme.background
            border.color: theme.colors.selection
            radius: theme.radius
        }

        contentItem: ScrollView {
            id: helpScroll
            implicitHeight: Math.min(helpCol.implicitHeight, Math.max(160, win.height - 96))
            implicitWidth: helpCol.implicitWidth
            contentWidth: availableWidth
            clip: true
            background: null
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            ColumnLayout {
                id: helpCol
                spacing: 8

                Repeater {
                    model: [
                        { keys: "Space", action: qsTr("Reproducir o pausar la lectura") },
                        { keys: "← →", action: qsTr("Página anterior o siguiente") },
                        { keys: "Shift+← →", action: qsTr("Fragmento anterior o siguiente (narración)") },
                        { keys: "↑ ↓", action: qsTr("Desplazarse (cambia de página en los bordes)") },
                        { keys: "PgUp / PgDn", action: qsTr("Página anterior o siguiente") },
                        { keys: "Ctrl+K", action: qsTr("Abrir paleta de comandos") },
                        { keys: "Ctrl+PgUp/Dn", action: qsTr("Capítulo anterior o siguiente") },
                        { keys: "Ctrl+G", action: qsTr("Ir a una página") },
                        { keys: "h j k l", action: qsTr("Vim NORMAL: navegar / cambiar de página en bordes") },
                        { keys: "d/u · Ctrl+D/U", action: qsTr("Desplazar media pantalla (con cambio en bordes)") },
                        { keys: "gg / Shift+G", action: qsTr("Ir a primera o última página") },
                        { keys: "/ · n / N", action: qsTr("Buscar en el libro y recorrer coincidencias") },
                        { keys: ":", action: qsTr("Comando Vim (:w, :q, :wq, :<página>)") },
                        { keys: "+ / - / 0", action: qsTr("Acercar, alejar o restablecer el zoom") },
                        { keys: "Z / Esc", action: qsTr("Modo foco (oculta barras; acercá el cursor para mostrarlas)") },
                        { keys: "F", action: qsTr("Seguir o dejar de seguir al lector") },
                        { keys: "S", action: qsTr("Alternar vista de doble página") },
                        { keys: "M", action: qsTr("Marcar la página actual") },
                        { keys: "Shift+H", action: qsTr("Resaltar el fragmento actual") },
                        { keys: "V · h/j/k/l/w/b/e/0/$", action: qsTr("Vim VISUAL: extender selección") },
                        { keys: "Y · 1–5 · Enter · a/n", action: qsTr("Guardar resaltado, color, barra o nota") },
                        { keys: "Ctrl+L", action: qsTr("Abrir biblioteca visual") },
                        { keys: "Ctrl+F", action: qsTr("Buscar en el libro") },
                        { keys: "Ctrl+Shift+F", action: qsTr("Buscar en toda la biblioteca") },
                        { keys: "Ctrl+B", action: qsTr("Abrir/cerrar panel de notas e índice") },
                        { keys: "Ctrl+J", action: qsTr("Smart Jump a figura/referencia") },
                        { keys: "Alt+←", action: qsTr("Volver del último salto") },
                        { keys: "Alt+→", action: qsTr("Avanzar en el historial de saltos") },
                        { keys: "[ / ]", action: qsTr("Bajar o subir la velocidad de lectura") },
                        { keys: "Ctrl+Shift+V", action: qsTr("Activar o desactivar la conversación por voz") },
                        { keys: "Ctrl+M", action: qsTr("Escuchar desde la barra") },
                        { keys: "?", action: qsTr("Mostrar u ocultar los atajos") },
                        { keys: "Q", action: qsTr("Salir") }
                    ]
                    delegate: RowLayout {
                        required property var modelData
                        spacing: 24

                        Label {
                            Layout.preferredWidth: 120
                            text: modelData.keys
                            color: theme.accent
                            font.bold: true
                        }
                        Label { text: modelData.action }
                    }
                }
            }
        }
    }

    DropArea {
        id: fileDropArea
        objectName: "fileDropArea"
        anchors.fill: parent
        z: 100
        keys: ["text/uri-list"]

        function isSupportedUrl(url) {
            const s = String(url || "").toLowerCase();
            return s.endsWith(".pdf") || s.endsWith(".epub");
        }

        onEntered: function(drag) {
            if (!drag.hasUrls) {
                drag.accepted = false;
                return;
            }
            for (let i = 0; i < drag.urls.length; ++i) {
                if (isSupportedUrl(drag.urls[i])) {
                    drag.accepted = true;
                    return;
                }
            }
            drag.accepted = false;
        }

        onDropped: function(drop) {
            if (!drop.hasUrls)
                return;
            for (let i = 0; i < drop.urls.length; ++i) {
                const candidate = String(drop.urls[i]);
                if (isSupportedUrl(candidate)) {
                    backend.importBookPath(candidate);
                    drop.acceptProposedAction();
                    return;
                }
            }
        }
    }

    Rectangle {
        objectName: "fileDropOverlay"
        anchors.fill: parent
        anchors.margins: 12
        z: 101
        visible: fileDropArea.containsDrag
        color: Qt.rgba(theme.background.r, theme.background.g, theme.background.b, 0.88)
        border.color: theme.accent
        border.width: 2
        radius: theme.radius

        Label {
            anchors.centerIn: parent
            text: qsTr("Soltá el PDF o EPUB para importar")
            color: theme.accent
            font.pixelSize: 20
            font.bold: true
        }
    }

    Timer {
        id: focusTopHideTimer
        interval: 350
        repeat: false
        onTriggered: {
            if (win.focusMode && !focusTopSensorHover.hovered && !toolbarHover.hovered && !scrubberHover.hovered)
                win.focusTopPeek = false;
        }
    }

    Timer {
        id: focusBottomHideTimer
        interval: 350
        repeat: false
        onTriggered: {
            if (win.focusMode && !focusBottomSensorHover.hovered && !questionPanelHover.hovered
                && !question.activeFocus && !win.vimCommandOpen)
                win.focusBottomPeek = false;
        }
    }

    Timer {
        id: focusRightHideTimer
        interval: 350
        repeat: false
        onTriggered: {
            if (win.focusMode && !focusRightSensorHover.hovered && !studyDrawerHover.hovered
                && !searchInput.activeFocus && !noteInput.activeFocus && !memoryInput.activeFocus
                && win.editingNoteId.length === 0)
                win.focusRightPeek = false;
        }
    }

    Item {
        id: focusTopSensor
        objectName: "focusTopSensor"
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        height: 16
        z: 45
        visible: win.focusMode

        HoverHandler {
            id: focusTopSensorHover
            onHoveredChanged: {
                if (hovered) {
                    focusTopHideTimer.stop();
                    win.focusTopPeek = true;
                } else {
                    focusTopHideTimer.restart();
                }
            }
        }
    }

    Item {
        id: focusBottomSensor
        objectName: "focusBottomSensor"
        anchors.bottom: parent.bottom
        anchors.left: parent.left
        anchors.right: parent.right
        height: 16
        z: 45
        visible: win.focusMode

        HoverHandler {
            id: focusBottomSensorHover
            onHoveredChanged: {
                if (hovered) {
                    focusBottomHideTimer.stop();
                    win.focusBottomPeek = true;
                } else {
                    focusBottomHideTimer.restart();
                }
            }
        }
    }

    Item {
        id: focusRightSensor
        objectName: "focusRightSensor"
        anchors.top: parent.top
        anchors.bottom: parent.bottom
        anchors.right: parent.right
        width: 14
        z: 45
        visible: win.focusMode && backend.size > 0

        HoverHandler {
            id: focusRightSensorHover
            onHoveredChanged: {
                if (hovered) {
                    focusRightHideTimer.stop();
                    win.focusRightPeek = true;
                } else {
                    focusRightHideTimer.restart();
                }
            }
        }
    }
}
