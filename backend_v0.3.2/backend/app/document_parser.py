"""Reusable subprocess for parsing untrusted retrieved documents, one framed request at a time.

The parent kills the process on a deadline, so a slow document never outlives its request."""
import asyncio
from contextlib import redirect_stdout
from importlib.util import find_spec
import json
import sys

from .crawl import MAX_DOCUMENT_CHARS, PageFailure, extract_page, extract_pdf


def parse(request, document):
    try:
        with redirect_stdout(sys.stderr):
            if request['pdf']:
                result = extract_pdf(document)
            else:
                result = asyncio.run(extract_page(document.decode('utf-8'), request['url'], mode=request['mode']))
        text, date, extractor = result
        return {'result': [text[:MAX_DOCUMENT_CHARS], date, extractor]}
    except PageFailure as error:
        return {'error': [error.status, error.code]}
    except Exception:  # one bad document must not end the shared process
        return {'error': ['extraction_failed', 'parser_process_failed']}


def main():
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    if find_spec('trafilatura') is not None:
        with redirect_stdout(sys.stderr):
            import trafilatura  # noqa: F401  the slow import happens before the first document arrives
    while line := source.readline():
        request = json.loads(line)
        document = source.read(request['length'])
        response = json.dumps(parse(request, document), ensure_ascii=False).encode('utf-8')
        sink.write(str(len(response)).encode() + b'\n' + response)
        sink.flush()


if __name__ == '__main__':
    main()
