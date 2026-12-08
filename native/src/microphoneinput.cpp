#include "microphoneinput.h"

#include <QAudioFormat>
#include <QAudioSource>
#include <QIODevice>
#include <QMediaDevices>

namespace {

QAudioFormat captureFormat() {
    QAudioFormat format;
    format.setSampleRate(16000);
    format.setChannelCount(1);
    format.setSampleFormat(QAudioFormat::Int16);
    return format;
}

} // namespace

MicrophoneInput::MicrophoneInput(QObject *parent) : VoiceInput(parent) {}

MicrophoneInput::~MicrophoneInput() {
    stop();
}

bool MicrophoneInput::available() const {
    const QAudioDevice device = QMediaDevices::defaultAudioInput();
    return !device.isNull() && device.isFormatSupported(captureFormat());
}

bool MicrophoneInput::start() {
    stop();
    if (!available())
        return false;
    m_source = new QAudioSource(QMediaDevices::defaultAudioInput(), captureFormat(), this);
    m_device = m_source->start();
    if (!m_device) {
        delete m_source;
        m_source = nullptr;
        return false;
    }
    connect(m_source, &QAudioSource::stateChanged, this, [this](QAudio::State state) {
        if (state == QAudio::StoppedState && m_source && m_source->error() != QAudio::NoError)
            emit inputError(tr("Se desconectó o falló el micrófono durante la conversación."));
    });
    connect(m_device, &QIODevice::readyRead, this, [this] {
        if (m_device)
            emit audioChunk(m_device->readAll());
    });
    return true;
}

void MicrophoneInput::stop() {
    if (m_device) {
        disconnect(m_device, nullptr, this, nullptr);
        m_device->close();
        m_device = nullptr;
    }
    if (m_source) {
        m_source->stop();
        m_source->deleteLater();
        m_source = nullptr;
    }
}
