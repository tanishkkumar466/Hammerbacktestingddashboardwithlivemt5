"""Live trading package.

engine: strategy loop and order management
accounts: saved accounts, slots and recovery
account_ipc / account_worker: isolated MT5 account processes
journal / history / history_view: trade records and inspection UI

Engine exports remain available from ``live`` for older serialized references.
Submodules load on demand so importing accounts/IPC does not initialize the GUI.
"""
from importlib import import_module

_MODULES = {'engine', 'accounts', 'account_ipc', 'account_worker', 'journal', 'history', 'history_view'}


def __getattr__(name):
    if name in _MODULES:
        return import_module('.' + name, __name__)
    if name.startswith('_'):
        raise AttributeError(name)
    engine = import_module('.engine', __name__)
    try:
        return getattr(engine, name)
    except AttributeError:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}') from None
