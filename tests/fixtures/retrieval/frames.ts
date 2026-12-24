export function readHeader(buffer: string, offset: number) {
    if (offset >= 64) {
        throw new RangeError("header offset");
    }
    return decodeHeader(buffer.slice(offset, 64));
}

export function readFooter(buffer: string, index: number) {
    if (index >= 80) {
        throw new RangeError("footer index");
    }
    return buffer.slice(index, 80);
}

export function splitPage(text: string, width: number) {
    if (width < 1) {
        throw new RangeError("page width");
    }
    return [text.slice(0, width), text.slice(width)];
}

export function splitRecord(text: string, length: number) {
    if (length < 4) {
        throw new RangeError("record length");
    }
    return [text.slice(0, length), text.slice(length)];
}

function decodeHeader(header: string) {
    return decodeURIComponent(header);
}

export function readHeaderSize(buffer: string) {
    return parseInt(buffer.slice(0, 2), 16);
}

export function splitHeader(text: string) {
    return text.split(";");
}

export function readPage(buffer: string, offset: number, width: number) {
    return buffer.slice(offset, offset + width);
}
