#pragma once

#include "voiceinput.h"

class QAudioSource;
class QIODevice;

// Default VoiceInput backed by Qt Multimedia's default input device.
class MicrophoneInput : public VoiceInput {
    Q_OBJECT
public:
    explicit MicrophoneInput(QObject *parent = nullptr);
    ~MicrophoneInput() override;

    bool available() const override;
    bool start() override;
    void stop() override;
    bool running() const override { return m_device != nullptr; }

private:
    QAudioSource *m_source = nullptr;
    QIODevice *m_device = nullptr;
};
