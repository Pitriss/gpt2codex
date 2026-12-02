#pragma once

#include <QApplication>
#include <QFontMetrics>
#include <QScrollBar>
#include <QWheelEvent>
#include <QWidget>

namespace g2c {
inline constexpr char queueScrollbackProperty[] = "g2cQueueScrollback";

// Both emulators own a QScrollBar linked to their screen history. Handle
// wheel events before TerminalDisplay can translate them to PTY input.
class QueueScrollback final : public QObject {
public:
    QueueScrollback(QWidget *view, QWidget *display) : QObject(display), view_(view) {
        display->installEventFilter(this);
    }

protected:
    bool eventFilter(QObject *watched, QEvent *event) override {
        if (event->type() != QEvent::Wheel || !view_->property(queueScrollbackProperty).toBool()) {
            return false;
        }
        auto *wheel = static_cast<QWheelEvent *>(event);
        auto *scroll = watched->findChild<QScrollBar *>();
        if (scroll) {
            if (wheel->phase() == Qt::ScrollBegin) { remainder_ = 0; }
            if (!wheel->pixelDelta().isNull()) {
                const int lineHeight = qMax(1, QFontMetrics(static_cast<QWidget *>(watched)->font()).height());
                remainder_ += qreal(wheel->pixelDelta().y()) / lineHeight;
            } else {
                remainder_ += qreal(wheel->angleDelta().y()) * QApplication::wheelScrollLines() / 120;
            }
            const int lines = int(remainder_);
            remainder_ -= lines;
            if (lines) { scroll->setValue(scroll->value() - lines); }
            if (wheel->phase() == Qt::ScrollEnd) { remainder_ = 0; }
        }
        wheel->accept();
        return true;
    }

private:
    QWidget *view_;
    qreal remainder_ = 0;
};
}
