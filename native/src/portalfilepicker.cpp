#include "portalfilepicker.h"

#include <QDBusConnection>
#include <QDBusMessage>
#include <QDBusPendingCallWatcher>
#include <QDBusPendingReply>
#include <QUrl>
#include <QUuid>
#include <utility>

namespace {

constexpr char portalService[] = "org.freedesktop.portal.Desktop";
constexpr char portalPath[] = "/org/freedesktop/portal/desktop";
constexpr char fileChooserInterface[] = "org.freedesktop.portal.FileChooser";
constexpr char requestInterface[] = "org.freedesktop.portal.Request";
constexpr char responseSignal[] = "Response";

} // namespace

PortalFilePicker::PortalFilePicker(QObject *parent)
    : QObject(parent) {}

PortalFilePicker::~PortalFilePicker() {
    if (!m_handle.isEmpty())
        QDBusConnection::sessionBus().disconnect(portalService, m_handle, requestInterface,
                                                  responseSignal, this,
                                                  SLOT(onResponse(uint, QVariantMap)));
}

void PortalFilePicker::pickFile(std::function<void(const QString &)> onResult) {
    if (m_onResult)
        return;

    auto bus = QDBusConnection::sessionBus();
    if (!bus.isConnected()) {
        onResult({});
        return;
    }

    QString sender = bus.baseService().mid(1);
    sender.replace('.', '_');
    const QString token = QStringLiteral("lector_") + QUuid::createUuid().toString(QUuid::Id128);
    m_handle = QStringLiteral("%1/request/%2/%3").arg(portalPath, sender, token);
    m_onResult = std::move(onResult);
    if (!bus.connect(portalService, m_handle, requestInterface, responseSignal, this,
                     SLOT(onResponse(uint, QVariantMap)))) {
        finish({});
        return;
    }

    QDBusMessage call = QDBusMessage::createMethodCall(portalService, portalPath,
                                                       fileChooserInterface, "OpenFile");
    call.setArguments({QString(), tr("Importar libro"),
                       QVariantMap{{"modal", true}, {"handle_token", token}}});

    auto *watcher = new QDBusPendingCallWatcher(bus.asyncCall(call), this);
    connect(watcher, &QDBusPendingCallWatcher::finished, this,
            [this, watcher, expected = m_handle] {
        const QDBusPendingReply<QDBusObjectPath> reply = *watcher;
        watcher->deleteLater();
        if (m_handle != expected)
            return;
        if (reply.isError()) {
            finish({});
            return;
        }
        const QString returnedPath = reply.value().path();
        if (returnedPath != expected) {
            auto bus = QDBusConnection::sessionBus();
            bus.disconnect(portalService, expected, requestInterface, responseSignal, this,
                           SLOT(onResponse(uint, QVariantMap)));
            m_handle = returnedPath;
            if (!bus.connect(portalService, m_handle, requestInterface, responseSignal, this,
                             SLOT(onResponse(uint, QVariantMap))))
                finish({});
        }
    });
}

void PortalFilePicker::onResponse(uint response, const QVariantMap &results) {
    const QStringList uris = results.value(QStringLiteral("uris")).toStringList();
    const QUrl url(uris.value(0));
    finish(response == 0 && url.isLocalFile() ? url.toLocalFile() : QString());
}

void PortalFilePicker::finish(const QString &path) {
    const QString handle = std::exchange(m_handle, {});
    QDBusConnection::sessionBus().disconnect(portalService, handle, requestInterface,
                                              responseSignal, this,
                                              SLOT(onResponse(uint, QVariantMap)));
    if (auto onResult = std::exchange(m_onResult, {}))
        onResult(path);
}
