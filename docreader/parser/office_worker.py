"""Run with LibreOffice's own Python, inside the Windows AppContainer only."""

import ctypes
import os
from pathlib import Path
import sys
import threading
import traceback


def main(source, target, extension):
    # The desktop launcher expects a named pipe outside the AppContainer.
    # LibreOfficeKit initializes the same local UNO runtime without that pipe.
    program = Path(sys.executable).parent
    if not (program / "mergedlo.dll").is_file():
        program = Path(os.environ["UNO_PATH"])
    library = ctypes.CDLL(str(program / "mergedlo.dll"))
    init = library.libreofficekit_hook_2
    init.argtypes = (ctypes.c_char_p, ctypes.c_char_p)
    init.restype = ctypes.c_void_p
    if not init(str(program).encode(), (Path.cwd() / "profile").as_uri().encode()):
        raise RuntimeError("Cannot initialize LibreOfficeKit")

    import uno
    import unohelper
    from com.sun.star.awt import XCallback

    context = uno.getComponentContext()

    # Impress requires the LibreOffice event thread. Calling it on the Python
    # main thread can deadlock even with Hidden=True.
    class Convert(unohelper.Base, XCallback):
        def notify(self, data):
            try:
                convert(context, source, target, extension)
            except Exception:
                traceback.print_exc()
                sys.stderr.flush()
                os._exit(1)
            os._exit(0)

    loop = context.ServiceManager.createInstanceWithContext("com.sun.star.awt.AsyncCallback", context)
    callback = Convert()
    loop.addCallback(callback, None)
    threading.Event().wait()  # The parent job enforces the deadline.


def convert(context, source, target, extension):
    from com.sun.star.beans import PropertyValue

    filters = {"doc": "MS Word 97", "docx": "Office Open XML Text",
               "pptx": "Impress MS PowerPoint 2007 XML", "xlsx": "Calc MS Excel 2007 XML"}
    desktop = context.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", context)
    options = tuple(PropertyValue(key, 0, value, 0) for key, value in (
        ("Hidden", True), ("Silent", True), ("ReadOnly", True),
        ("MacroExecutionMode", 0), ("UpdateDocMode", 0),
    ))
    document = desktop.loadComponentFromURL(Path(source).as_uri(), "_blank", 0, options)
    if document is None:
        raise RuntimeError("LibreOffice could not open the input")
    try:
        document.storeToURL(Path(target).as_uri(), (PropertyValue("FilterName", 0, filters[extension], 0),))
    finally:
        document.close(True)


if __name__ == "__main__":
    main(*sys.argv[1:])
