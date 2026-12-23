"""单独进程里运行：从标准输入读 PDF，把每页的文字和图片以 JSON 写到标准输出。

PDF 解析库是 C++ 写的，不支持多线程，遇到畸形文件可能卡死或崩溃；放在单独进程里，最坏也只是这份文件读不了，
不会拖垮正在服务其他人的 ERP。这个文件不导入 Django，也不访问数据库。
"""

import base64
import json
import struct
import sys
import zlib

LONGEST = 2200  # 图片长边像素：小字看得清，又不至于超过服务商的图片大小限制


def png(width, height, stride, pixels):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    rows = b''.join(b'\x00' + pixels[row * stride : row * stride + width] for row in range(height))
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 0, 0, 0, 0))
        + chunk(b'IDAT', zlib.compress(rows, 6))
        + chunk(b'IEND', b'')
    )


def main(limit):
    import pypdfium2

    document = pypdfium2.PdfDocument(sys.stdin.buffer.read())
    count = len(document)
    pages = []
    if count <= limit:
        for page in document:
            text = page.get_textpage().get_text_bounded()
            bitmap = page.render(scale=min(2.4, LONGEST / max(page.get_size())), grayscale=True)
            image = png(bitmap.width, bitmap.height, bitmap.stride, bytes(bitmap.buffer))
            pages.append({'text': text, 'image': base64.b64encode(image).decode()})
    json.dump({'count': count, 'pages': pages}, sys.stdout)


if __name__ == '__main__':
    main(int(sys.argv[1]))
