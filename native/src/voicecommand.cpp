#include "voicecommand.h"

#include <QRegularExpression>
#include <QSet>

#include <algorithm>

namespace {

using StringSet = QSet<QString>;

const StringSet &leadingPoliteness() {
    static const StringSet words{
        QStringLiteral("che"), QStringLiteral("dale"), QStringLiteral("lumbre"),
        QStringLiteral("hola"), QStringLiteral("buenas"), QStringLiteral("oye"),
        QStringLiteral("oi"), QStringLiteral("escucha"), QStringLiteral("oime"),
    };
    return words;
}

const StringSet &openVerbs() {
    static const StringSet words{
        QStringLiteral("abri"), QStringLiteral("abrime"), QStringLiteral("abre"),
        QStringLiteral("abreme"), QStringLiteral("abra"), QStringLiteral("abran"),
        QStringLiteral("abrir"), QStringLiteral("abrirme"),
    };
    return words;
}

const StringSet &openPhrases() {
    // Two-word request forms, already normalized.
    static const StringSet phrases{
        QStringLiteral("quiero abrir"), QStringLiteral("necesito abrir"),
        QStringLiteral("podes abrir"), QStringLiteral("podrias abrir"),
        QStringLiteral("puedes abrir"), QStringLiteral("me abris"),
        QStringLiteral("me abres"), QStringLiteral("me abri"),
    };
    return phrases;
}

const StringSet &connectors() {
    // Articles, prepositions and "que se llama" fillers. The same set is
    // removed from catalog titles before comparing, so "La casa" and "la casa"
    // stay equivalent without guessing which word is part of the title.
    static const StringSet words{
        QStringLiteral("el"), QStringLiteral("la"), QStringLiteral("los"),
        QStringLiteral("las"), QStringLiteral("un"), QStringLiteral("una"),
        QStringLiteral("unos"), QStringLiteral("unas"), QStringLiteral("al"),
        QStringLiteral("del"), QStringLiteral("de"), QStringLiteral("a"),
        QStringLiteral("mi"), QStringLiteral("mis"), QStringLiteral("este"),
        QStringLiteral("esta"), QStringLiteral("estos"), QStringLiteral("estas"),
        QStringLiteral("ese"), QStringLiteral("esa"), QStringLiteral("esos"),
        QStringLiteral("esas"), QStringLiteral("aquel"), QStringLiteral("aquella"),
        QStringLiteral("aquellos"), QStringLiteral("aquellas"),
        QStringLiteral("llamado"), QStringLiteral("llamada"), QStringLiteral("titulado"),
        QStringLiteral("titulada"), QStringLiteral("que"), QStringLiteral("se"),
        QStringLiteral("llama"),
    };
    return words;
}

const StringSet &mediaWords() {
    static const StringSet words{
        QStringLiteral("pdf"), QStringLiteral("pdfs"), QStringLiteral("epub"),
        QStringLiteral("libro"), QStringLiteral("libros"), QStringLiteral("documento"),
        QStringLiteral("documentos"), QStringLiteral("archivo"), QStringLiteral("archivos"),
        QStringLiteral("texto"), QStringLiteral("textos"),
    };
    return words;
}

const StringSet &closingPoliteness() {
    static const StringSet words{QStringLiteral("gracias")};
    return words;
}

QStringList normalizedWords(const QString &text) {
    return VoiceCommand::normalize(text).split(QLatin1Char(' '), Qt::SkipEmptyParts);
}

QStringList withoutLeadingFillers(QStringList words) {
    while (!words.isEmpty()
           && (connectors().contains(words.first()) || mediaWords().contains(words.first())))
        words.removeFirst();
    return words;
}

QString normalizeText(const QString &text) {
    const QString decomposed = text.normalized(QString::NormalizationForm_D);
    QString out;
    out.reserve(decomposed.size());
    bool pendingSpace = false;
    for (const QChar character : decomposed) {
        const auto category = character.category();
        if (category == QChar::Mark_NonSpacing || category == QChar::Mark_SpacingCombining
            || category == QChar::Mark_Enclosing)
            continue;
        if (character.isLetterOrNumber()) {
            if (pendingSpace && !out.isEmpty())
                out += QLatin1Char(' ');
            out += character.toLower();
            pendingSpace = false;
        } else {
            pendingSpace = true;
        }
    }
    return out;
}

QString trailingExtension(const QString &text) {
    static const QRegularExpression extension(
        QStringLiteral("\\.\\s*(pdf|epub)\\s*[.!]*\\s*$"), QRegularExpression::CaseInsensitiveOption);
    const auto match = extension.match(text);
    return match.hasMatch() ? match.captured(1).toLower() : QString();
}

QString withoutExtension(const QString &title) {
    static const QRegularExpression extension(
        QStringLiteral("\\.\\s*(?:pdf|epub)\\s*[.!]*\\s*$"), QRegularExpression::CaseInsensitiveOption);
    QString out = title.trimmed();
    out.remove(extension);
    return out;
}

struct Entry {
    QString id;
    QString title;
    QString kind;
    QString full;     // normalized title without file extension
    QString stripped; // the same, without leading articles/fillers
    QStringList words;
};

bool startsWithWords(const QString &candidate, const QString &prefix) {
    return !prefix.isEmpty() && (candidate == prefix || candidate.startsWith(prefix + QLatin1Char(' ')));
}

} // namespace

namespace VoiceCommand {

QString normalize(const QString &text) {
    return normalizeText(text);
}

OpenRequest parseOpenCommand(const QString &transcript) {
    OpenRequest request;
    const QString trimmed = transcript.trimmed();
    if (trimmed.isEmpty())
        return request;

    // Questions keep their existing path: they are never commands.
    if (trimmed.startsWith(QChar(0x00BF)) || trimmed.endsWith(QLatin1Char('?')))
        return request;

    QStringList words = normalizedWords(trimmed);
    if (words.isEmpty())
        return request;

    // Optional wake word or politeness before the verb: "che, abrí…",
    // "por favor abrí…", "lumbre abrí…".
    int index = 0;
    while (index < words.size()) {
        if (words[index] == QStringLiteral("por") && index + 1 < words.size()
            && words[index + 1] == QStringLiteral("favor")) {
            index += 2;
            continue;
        }
        if (leadingPoliteness().contains(words[index])) {
            ++index;
            continue;
        }
        break;
    }

    int verbWords = 0;
    if (index < words.size()) {
        if (openVerbs().contains(words[index])) {
            verbWords = 1;
        } else if (index + 1 < words.size()
                   && openPhrases().contains(words[index] + QLatin1Char(' ') + words[index + 1])) {
            verbWords = 2;
        }
    }
    if (verbWords == 0)
        return request;

    request.isCommand = true;
    request.extension = trailingExtension(trimmed);

    QStringList rest = words.mid(index + verbWords);

    // Trailing politeness belongs to the request, not to the title.
    bool changed = true;
    while (changed && !rest.isEmpty()) {
        changed = false;
        if (rest.size() >= 2 && rest[rest.size() - 2] == QStringLiteral("por")
            && rest.last() == QStringLiteral("favor")) {
            rest.resize(rest.size() - 2);
            changed = true;
            continue;
        }
        if (closingPoliteness().contains(rest.last())) {
            rest.removeLast();
            changed = true;
        }
    }

    // "…en pdf", "…pdf": the container is not part of the title.
    if (rest.size() >= 2 && (rest.last() == QStringLiteral("pdf") || rest.last() == QStringLiteral("epub"))
        && rest[rest.size() - 2] == QStringLiteral("en")) {
        rest.resize(rest.size() - 2);
    } else if (!rest.isEmpty() && mediaWords().contains(rest.last())) {
        rest.removeLast();
    }

    // "abrí, por favor, el PDF…": the politeness is not part of the title.
    bool filling = true;
    while (filling && !rest.isEmpty()) {
        filling = false;
        if (rest.size() >= 2 && rest[0] == QStringLiteral("por") && rest[1] == QStringLiteral("favor")) {
            rest.remove(0, 2);
            filling = true;
            continue;
        }
        if (connectors().contains(rest.first()) || mediaWords().contains(rest.first())) {
            rest.removeFirst();
            filling = true;
        }
    }
    request.query = rest.join(QLatin1Char(' '));
    return request;
}

Resolution resolveOpen(const OpenRequest &request, const QVariantList &library) {
    Resolution resolution;
    if (!request.isCommand) {
        resolution.status = Resolution::NotACommand;
        return resolution;
    }
    resolution.query = request.query;
    if (request.query.isEmpty()) {
        resolution.status = Resolution::NoQuery;
        return resolution;
    }

    QList<Entry> entries;
    QSet<QString> seen;
    for (const QVariant &value : library) {
        const QVariantMap book = value.toMap();
        const QString id = book.value(QStringLiteral("id")).toString();
        const QString title = book.value(QStringLiteral("title")).toString();
        if (id.isEmpty() || title.isEmpty() || seen.contains(id))
            continue;
        seen.insert(id);
        Entry entry;
        entry.id = id;
        entry.title = title;
        entry.kind = book.value(QStringLiteral("kind")).toString();
        entry.full = normalizeText(withoutExtension(title));
        entry.words = entry.full.split(QLatin1Char(' '), Qt::SkipEmptyParts);
        entry.stripped = withoutLeadingFillers(entry.words).join(QLatin1Char(' '));
        entries.append(entry);
    }
    if (entries.isEmpty()) {
        resolution.status = Resolution::NoCatalog;
        return resolution;
    }

    const QStringList queryWords = request.query.split(QLatin1Char(' '), Qt::SkipEmptyParts);
    const auto exact = [&request](const Entry &entry) {
        return entry.full == request.query || entry.stripped == request.query;
    };
    const auto prefix = [&request](const Entry &entry) {
        return startsWithWords(entry.full, request.query)
            || startsWithWords(entry.stripped, request.query);
    };
    const auto tokens = [&queryWords](const Entry &entry) {
        return std::all_of(queryWords.cbegin(), queryWords.cend(),
                           [&entry](const QString &word) { return entry.words.contains(word); });
    };
    const auto substring = [&request](const Entry &entry) {
        return request.query.size() >= 3
            && (entry.full.contains(request.query) || entry.stripped.contains(request.query));
    };

    // Strongest tier wins: exact title, then a word prefix, then all spoken
    // words, then a plain substring. Ties inside a tier stay ambiguous.
    const auto collect = [&entries](const auto &test) {
        QList<Entry> found;
        for (const Entry &entry : entries)
            if (test(entry))
                found.append(entry);
        return found;
    };
    QList<Entry> matches = collect(exact);
    if (matches.isEmpty())
        matches = collect(prefix);
    if (matches.isEmpty())
        matches = collect(tokens);
    if (matches.isEmpty())
        matches = collect(substring);

    if (matches.size() > 1 && !request.extension.isEmpty()) {
        QList<Entry> sameKind;
        for (const Entry &entry : matches)
            if (entry.kind.compare(request.extension, Qt::CaseInsensitive) == 0)
                sameKind.append(entry);
        // An explicit extension only breaks ties; it never invents a match.
        if (!sameKind.isEmpty())
            matches = sameKind;
    }

    if (matches.size() == 1) {
        resolution.status = Resolution::Match;
        resolution.id = matches.first().id;
        resolution.title = matches.first().title;
        return resolution;
    }
    if (matches.isEmpty()) {
        resolution.status = Resolution::NoMatch;
        return resolution;
    }

    resolution.status = Resolution::Ambiguous;
    for (const Entry &entry : matches)
        if (!resolution.candidates.contains(entry.title))
            resolution.candidates.append(entry.title);
    return resolution;
}

} // namespace VoiceCommand
