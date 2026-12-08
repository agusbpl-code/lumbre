from io import BytesIO
from zipfile import ZipFile


def epub():
    stream = BytesIO()
    with ZipFile(stream, 'w') as book:
        book.writestr('META-INF/container.xml', '<container><rootfiles><rootfile full-path="OEBPS/book.opf"/></rootfiles></container>')
        book.writestr('OEBPS/book.opf', '''<package><metadata><title>Libro de prueba</title></metadata>
            <manifest><item id="b" href="b.xhtml"/><item id="a" href="A%20uno.xhtml"/></manifest>
            <spine><itemref idref="a"/><itemref idref="b"/></spine></package>''')
        book.writestr('OEBPS/b.xhtml', '<html><p>Segundo capítulo.</p></html>')
        book.writestr('OEBPS/A uno.xhtml', '<html><head><title>Invisible</title></head><p>Primer capítulo.</p><p>Otra frase.</p></html>')
    return stream.getvalue()


def pdf():
    draw = b'BT /F1 19 Tf 50 720 Td (La primera frase. La segunda frase.) Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Length %d >>\nstream\n%s\nendstream' % (len(draw), draw),
    ]
    out = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b'%d 0 obj\n%s\nendobj\n' % (i, obj)
    xref = len(out)
    out += b'xref\n0 6\n0000000000 65535 f \n'
    out += b''.join(b'%010d 00000 n \n' % offset for offset in offsets)
    return out + b'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % xref
