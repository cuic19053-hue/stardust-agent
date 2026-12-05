"""Serialized access to PDFium, which has process-global native state."""
from contextlib import closing, contextmanager
from threading import Lock


_PDFIUM_LOCK = Lock()


@contextmanager
def open_pdf(source):
    # Both server.proposal and proposal import this module by its canonical name.
    with _PDFIUM_LOCK:
        import pypdfium2

        with closing(pypdfium2.PdfDocument(source)) as document:
            yield document


def save_page_png(page, destination, *, scale):
    """Save a page from open_pdf while its bitmap and borrowed PIL buffer are live."""
    with closing(page.render(scale=scale)) as bitmap, closing(bitmap.to_pil()) as image:
        image.save(destination, format="PNG")
