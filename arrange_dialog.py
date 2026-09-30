"""
Show / hide + reorder lists (History columns, metrics, metric tabs, Compare metrics).
Tick to show, drag or Move up / down to reorder; locked items always stay shown.
"""
from __future__ import annotations

from typing import Iterable, List, Optional, Sequence, Tuple

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)


class ArrangeList(QWidget):
    def __init__(self, items: Sequence[Tuple[str, str]], order: Sequence[str],
                 visible: Iterable[str], *, default_order: Optional[Sequence[str]] = None,
                 default_visible: Optional[Iterable[str]] = None, locked: Iterable[str] = (),
                 searchable: bool = False, parent=None):
        super().__init__(parent)
        self._labels = dict(items)
        self._locked = set(locked)
        self._default_order = list(default_order or [k for k, _ in items])
        self._default_visible = set(default_visible if default_visible is not None else self._labels)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        if searchable:
            self.search = QLineEdit()
            self.search.setPlaceholderText("Search…")
            self.search.setClearButtonEnabled(True)
            self.search.textChanged.connect(self._filter)
            lay.addWidget(self.search)
        else:
            self.search = None
        body = QHBoxLayout()
        self.list = QListWidget()
        self.list.setDragDropMode(QAbstractItemView.InternalMove)
        self.list.setDefaultDropAction(Qt.MoveAction)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        body.addWidget(self.list, 1)
        side = QVBoxLayout()
        for text, slot in (("Move up", lambda: self._move(-1)), ("Move down", lambda: self._move(1)),
                           ("To top", lambda: self._move_to(0)), ("To bottom", lambda: self._move_to(-1)),
                           (None, None), ("Show all", lambda: self._check_all(True)),
                           ("Hide all", lambda: self._check_all(False)), ("Reset", self.reset)):
            if text is None:
                side.addSpacing(10)
                continue
            btn = QPushButton(text)
            btn.setObjectName("secondaryButton")
            btn.clicked.connect(slot)
            side.addWidget(btn)
        side.addStretch()
        body.addLayout(side)
        lay.addLayout(body, 1)
        self._fill(order, set(visible))

    def _fill(self, order: Sequence[str], visible: set) -> None:
        self.list.clear()
        keys = [k for k in order if k in self._labels] + [k for k in self._labels if k not in order]
        for key in dict.fromkeys(keys):
            item = QListWidgetItem(self._labels[key])
            item.setData(Qt.UserRole, key)
            flags = item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsDragEnabled
            flags &= ~Qt.ItemIsDropEnabled
            item.setFlags(flags)
            item.setCheckState(Qt.Checked if (key in visible or key in self._locked) else Qt.Unchecked)
            if key in self._locked:
                item.setToolTip("Always shown")
                item.setFlags(item.flags() & ~Qt.ItemIsUserCheckable)
            self.list.addItem(item)

    def _filter(self, text: str) -> None:
        needle = text.strip().lower()
        for i in range(self.list.count()):
            it = self.list.item(i)
            it.setHidden(bool(needle) and needle not in it.text().lower())

    def _move(self, step: int) -> None:
        row = self.list.currentRow()
        target = row + step
        if row < 0 or not 0 <= target < self.list.count():
            return
        item = self.list.takeItem(row)
        self.list.insertItem(target, item)
        self.list.setCurrentRow(target)

    def _move_to(self, where: int) -> None:
        row = self.list.currentRow()
        if row < 0:
            return
        item = self.list.takeItem(row)
        target = 0 if where == 0 else self.list.count()
        self.list.insertItem(target, item)
        self.list.setCurrentRow(target)

    def _check_all(self, on: bool) -> None:
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.isHidden():
                continue
            key = it.data(Qt.UserRole)
            it.setCheckState(Qt.Checked if (on or key in self._locked) else Qt.Unchecked)

    def reset(self) -> None:
        if self.search is not None:
            self.search.clear()
        self._fill(self._default_order, self._default_visible)

    def order(self) -> List[str]:
        return [str(self.list.item(i).data(Qt.UserRole)) for i in range(self.list.count())]

    def visible(self) -> List[str]:
        return [str(self.list.item(i).data(Qt.UserRole)) for i in range(self.list.count())
                if self.list.item(i).checkState() == Qt.Checked]


class ArrangeDialog(QDialog):
    """One or more ArrangeList pages (tabs) with OK / Cancel."""

    def __init__(self, title: str, hint: str, pages: Sequence[Tuple[str, ArrangeList]],
                 parent=None, extra: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 560)
        lay = QVBoxLayout(self)
        tip = QLabel(hint)
        tip.setWordWrap(True)
        tip.setObjectName("sectionHint")
        lay.addWidget(tip)
        if extra is not None:
            lay.addWidget(extra)
        if len(pages) == 1:
            lay.addWidget(pages[0][1], 1)
        else:
            tabs = QTabWidget()
            for name, page in pages:
                tabs.addTab(page, name)
            lay.addWidget(tabs, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
