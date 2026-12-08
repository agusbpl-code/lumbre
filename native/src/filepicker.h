#pragma once

#include <QString>
#include <functional>

// Selecciona un archivo a través del portal del escritorio (xdg-desktop-portal,
// interfaz FileChooser sobre D-Bus). Nunca usa QFileDialog ni QtQuick.Dialogs:
// el portal del escritorio decide el diálogo nativo y la app nunca ve rutas
// ajenas a la que el usuario elige. Las pruebas inyectan un FilePicker falso
// que devuelve una ruta de fixture sin mostrar diálogo alguno.
class FilePicker {
public:
    virtual ~FilePicker() = default;
    // Llama a onResult con la ruta local del archivo elegido, o vacía si el
    // usuario cancela o el portal no responde.
    virtual void pickFile(std::function<void(const QString &)> onResult) = 0;
};
