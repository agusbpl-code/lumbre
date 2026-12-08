#pragma once

#include "filepicker.h"

#include <QObject>
#include <QVariantMap>
#include <QString>

// xdg-desktop-portal FileChooser sobre D-Bus: abre el nativo de archivos del
// escritorio y devuelve la ruta elegida. Requiere xdg-desktop-portal en sesión;
// si falta el servicio, pickFile llama al callback con una ruta vacía.
class PortalFilePicker : public QObject, public FilePicker {
    Q_OBJECT
public:
    explicit PortalFilePicker(QObject *parent = nullptr);
    ~PortalFilePicker() override;
    void pickFile(std::function<void(const QString &)> onResult) override;

private Q_SLOTS:
    void onResponse(uint response, const QVariantMap &results);

private:
    void finish(const QString &path);
    std::function<void(const QString &)> m_onResult;
    QString m_handle;
};
