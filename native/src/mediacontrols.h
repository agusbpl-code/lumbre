#pragma once

class Controller;
class QQuickWindow;

bool raiseRunningReader();
bool installMediaControls(Controller *reader, QQuickWindow *window);
