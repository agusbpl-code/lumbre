// lector-native — an optional Qt Quick window for the Lector sample.

#include <QElapsedTimer>
#include <QFile>
#include <QGuiApplication>
#include <QJsonDocument>
#include <QJsonObject>
#include <QKeySequence>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QQuickStyle>
#include <QQuickWindow>
#include <QTimer>
#include <QUrl>

#include "controller.h"
#include "mediacontrols.h"
#include "pageimageprovider.h"
#include "theme.h"

namespace {

QString smokePath(const QStringList &arguments) {
    const int index = arguments.indexOf(QStringLiteral("--smoke"));
    return index >= 0 && index + 1 < arguments.size() ? arguments.at(index + 1) : QString();
}

void writeMilestones(const QString &path, const QJsonObject &milestones) {
    QFile file(path);
    if (file.open(QIODevice::WriteOnly))
        file.write(QJsonDocument(milestones).toJson(QJsonDocument::Compact));
}

} // namespace

int main(int argc, char *argv[]) {
    QGuiApplication app(argc, argv);
    app.setApplicationName("lector-native");
    app.setApplicationVersion("0.1.0");
    // Matches the Wayland app id, and lector-native.desktop once packaged.
    app.setDesktopFileName("lector-native");

    const bool testing = app.arguments().contains(QStringLiteral("--smoke"))
        || qEnvironmentVariableIsSet("OMARCHY_LOOK_SCREENSHOT");
    if (!testing && raiseRunningReader())
        return 0;

    QQuickStyle::setStyle("Material");

    Theme theme;
    Controller backend;

    QQmlApplicationEngine engine;
    engine.addImageProvider(QStringLiteral("lumbrepage"), new PageImageProvider(backend.pageImageCache()));
    backend.setImageProviderRegistered(true);
    engine.rootContext()->setContextProperty("theme", &theme);
    engine.rootContext()->setContextProperty("backend", &backend);
    engine.load(QUrl("qrc:/Main.qml"));
    if (engine.rootObjects().isEmpty())
        return 1;
    auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst());

    if (!testing && window && installMediaControls(&backend, window))
        window->setProperty("barControlsAvailable", true);

    // `omarchy agent look app` sets these to draw the window without a display:
    // size it, press the keys through its Shortcuts, save it once settled, quit.
    if (const QString shot = qEnvironmentVariable("OMARCHY_LOOK_SCREENSHOT"); !shot.isEmpty()) {
        const QStringList size = qEnvironmentVariable("OMARCHY_LOOK_SIZE").split('x');
        if (window && size.size() == 2)
            window->resize(size[0].toInt(), size[1].toInt());
        const QStringList keys = qEnvironmentVariable("OMARCHY_LOOK_KEYS").split(' ', Qt::SkipEmptyParts);
        for (int i = 0; i < keys.size(); ++i) {
            QTimer::singleShot(800 + i * 300, &app, [&engine, key = QKeySequence(keys[i])] {
                for (QObject *shortcut : engine.rootObjects().constFirst()->findChildren<QObject *>()) {
                    if (qstrcmp(shortcut->metaObject()->className(), "QQuickShortcut") == 0
                        && shortcut->property("enabled").toBool()
                        && QKeySequence(shortcut->property("sequence").toString()) == key) {
                        QMetaObject::invokeMethod(shortcut, "activated");
                        break;
                    }
                }
            });
        }
        const int delay = qEnvironmentVariableIsSet("OMARCHY_LOOK_DELAY_MS") ? qEnvironmentVariableIntValue("OMARCHY_LOOK_DELAY_MS") : 1500;
        QTimer::singleShot(800 + keys.size() * 300 + delay, &app, [&engine, shot] {
            if (auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst()))
                window->grabWindow().save(shot);
            QCoreApplication::quit();
        });
    }

    // `--smoke <file>` opens the window, loads the sample, plays it once, and
    // writes the milestones it reached before quitting, so a headed run can be
    // measured without driving the window from outside.
    const QString smoke = smokePath(app.arguments());
    if (!smoke.isEmpty() && window) {
        QElapsedTimer clock;
        QJsonObject milestones;
        bool finished = false;
        clock.start();

        auto finish = [&](int code) {
            if (finished)
                return;
            finished = true;
            writeMilestones(smoke, milestones);
            qInfo().noquote() << QJsonDocument(milestones).toJson(QJsonDocument::Compact);
            QCoreApplication::exit(code);
        };

        QObject::connect(window, &QQuickWindow::frameSwapped, &app, [&] {
            if (!milestones.contains(QStringLiteral("window_exposed_ms")))
                milestones.insert(QStringLiteral("window_exposed_ms"), clock.elapsed());
        });
        QObject::connect(&backend, &Controller::readyChanged, &app, [&] {
            if (backend.ready() && !milestones.contains(QStringLiteral("ready_ms")))
                milestones.insert(QStringLiteral("ready_ms"), clock.elapsed());
        });
        QObject::connect(&backend, &Controller::modeChanged, &app, [&] {
            if (backend.mode() == QStringLiteral("paused") && backend.size() > 0
                && !milestones.contains(QStringLiteral("book_loaded_ms"))) {
                milestones.insert(QStringLiteral("book_loaded_ms"), clock.elapsed());
                backend.play();
            }
            if (backend.mode() == QStringLiteral("error") && !milestones.contains(QStringLiteral("error"))) {
                milestones.insert(QStringLiteral("error"), backend.error());
                finish(1);
            }
            if (backend.mode() == QStringLiteral("finished")) {
                milestones.insert(QStringLiteral("finished_ms"), clock.elapsed());
                finish(0);
            }
        });
        QObject::connect(&backend, &Controller::audioRequested, &app, [&](const QUrl &) {
            if (!milestones.contains(QStringLiteral("audio_requested_ms")))
                milestones.insert(QStringLiteral("audio_requested_ms"), clock.elapsed());
        });
        QObject::connect(&backend, &Controller::playbackStarted, &app, [&] {
            if (!milestones.contains(QStringLiteral("playback_started_ms")))
                milestones.insert(QStringLiteral("playback_started_ms"), clock.elapsed());
        });
        QTimer::singleShot(60000, &app, [&] {
            milestones.insert(QStringLiteral("timeout"), true);
            finish(2);
        });
    }

    backend.start();
    return app.exec();
}
