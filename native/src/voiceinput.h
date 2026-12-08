#pragma once

#include <QByteArray>
#include <QObject>

// A mono 16 kHz signed-16 capture source for the optional voice conversation.
//
// The controller only reads from it while conversation mode is explicitly on
// and the book is being read. Tests inject a fake instance so transitions can
// be exercised without a real microphone.
class VoiceInput : public QObject {
    Q_OBJECT
public:
    explicit VoiceInput(QObject *parent = nullptr) : QObject(parent) {}

    virtual bool available() const = 0;
    virtual bool start() = 0;
    virtual void stop() = 0;
    virtual bool running() const = 0;

signals:
    void audioChunk(const QByteArray &pcm);
    void inputError(const QString &message);
};
