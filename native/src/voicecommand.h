#pragma once

#include <QString>
#include <QStringList>
#include <QVariantList>

// Recognition of "Abrí tal PDF" against the local catalog.
//
// This module is deliberately pure: it knows nothing about the network, QML or
// the filesystem. It receives the transcript and the book list already
// published by GET /books (id, title, kind) and decides whether there is an
// explicit open request. Questions and ordinary dictation stay out.
namespace VoiceCommand {

// Only imperative/infinitive open requests at the start of the sentence count.
// A question mark (or an opening ¿) always keeps the text as a question.
struct OpenRequest {
    bool isCommand = false;
    QString query;     // normalized words that name the book
    QString extension; // "pdf" or "epub" when the transcript ended with one
};

struct Resolution {
    enum Status {
        NotACommand,
        NoQuery,
        NoCatalog,
        NoMatch,
        Ambiguous,
        Match,
    };

    Status status = NotACommand;
    QString id;
    QString title;
    QString query;
    QStringList candidates; // titles, in catalog order
};

// Lowercase, accent-folded, punctuation collapsed to single spaces.
QString normalize(const QString &text);

OpenRequest parseOpenCommand(const QString &transcript);

Resolution resolveOpen(const OpenRequest &request, const QVariantList &library);

} // namespace VoiceCommand
