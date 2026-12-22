"""HTTP/1.1-клиент на чистых сокетах с CLI (curl-подобные аргументы)."""

import argparse
import socket
import ssl
import sys
import urllib.parse
from pathlib import Path


class HttpResponse:
    """Модель HTTP-ответа."""

    def __init__(
        self,
        status_code: int,
        reason: str,
        headers: dict[str, str],
        raw_headers: list[tuple[str, str]],
        body: bytes,
    ) -> None:
        self.status_code = status_code
        self.reason = reason
        self.headers = headers
        self.raw_headers = raw_headers
        self.body = body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def split_url(url: str) -> tuple[str, str, int, str, str]:
    """Разбор URL на схему, хост, порт, путь запроса и заголовок Host."""
    if not url.lower().startswith(("http://", "https://")):
        url = "http://" + url
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Неподдерживаемый протокол: {scheme}")

    host = parsed.hostname
    if not host:
        raise ValueError("В URL отсутствует host")

    port = parsed.port or (443 if scheme == "https" else 80)
    target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    host_header = (
        f"{host}:{port}" if parsed.port and parsed.port not in (80, 443) else host
    )
    return scheme, host, port, target, host_header


def read_chunked(rfile) -> bytes:
    """Чтение тела ответа с Transfer-Encoding: chunked."""
    body = bytearray()
    while True:
        line = rfile.readline()
        if not line:
            break
        size_str = line.split(b";")[0].strip()
        if not size_str:
            continue
        size = int(size_str, 16)
        if size == 0:
            while rfile.readline().strip():
                pass
            break

        chunk = bytearray()
        while len(chunk) < size:
            part = rfile.read(size - len(chunk))
            if not part:
                raise ConnectionError(
                    "Соединение разорвано во время чтения chunked-тела"
                )
            chunk.extend(part)
        body.extend(chunk)
        rfile.readline()  # пропуск завершающего CRLF чанка
    return bytes(body)


def read_exact(rfile, size: int) -> bytes:
    """Чтение точного количества байт из потока сокета."""
    buf = bytearray()
    while len(buf) < size:
        chunk = rfile.read(size - len(buf))
        if not chunk:
            raise ConnectionError(f"Ожидалось {size} байт, получено {len(buf)}")
        buf.extend(chunk)
    return bytes(buf)


def parse_response(rfile, method: str = "GET") -> HttpResponse:
    """Разбор статус-строки, заголовков и тела ответа."""
    status_line = rfile.readline().decode("latin1").rstrip("\r\n")
    if not status_line:
        raise ConnectionError("Пустой ответ от сервера")

    parts = status_line.split(" ", 2)
    if len(parts) < 2:
        raise ValueError(f"Некорректная строка статуса: {status_line!r}")
    status_code = int(parts[1])
    reason = parts[2] if len(parts) > 2 else ""

    headers: dict[str, str] = {}
    raw_headers: list[tuple[str, str]] = []

    while True:
        line = rfile.readline().decode("latin1").rstrip("\r\n")
        if not line:
            break
        if ":" in line:
            name, value = line.split(":", 1)
            name, value = name.strip(), value.strip()
            raw_headers.append((name, value))
            lowered = name.lower()
            headers[lowered] = (
                value if lowered not in headers else f"{headers[lowered]}, {value}"
            )

    # Для HEAD, 1xx, 204 и 304 тело всегда пустое
    if (
        method.upper() == "HEAD"
        or 100 <= status_code < 200
        or status_code in (204, 304)
    ):
        body = b""
    elif "chunked" in headers.get("transfer-encoding", "").lower():
        body = read_chunked(rfile)
    elif "content-length" in headers:
        body = read_exact(rfile, int(headers["content-length"]))
    else:
        body = rfile.read()

    return HttpResponse(status_code, reason, headers, raw_headers, body)


class HttpClient:
    """HTTP/1.1 клиент на стандартных сокетах."""

    def __init__(self, timeout: float = 10.0, verbose: bool = False) -> None:
        self.timeout = timeout
        self.verbose = verbose

    def send(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> HttpResponse:
        if not url.lower().startswith(("http://", "https://")):
            url = "http://" + url
        method = method.upper()
        max_redirects = 10
        for redirects in range(max_redirects + 1):
            resp = self._send_once(method, url, headers, body)
            location = resp.headers.get("location")
            if not location or resp.status_code not in (300, 301, 302, 303, 307, 308):
                return resp
            if redirects == max_redirects:
                raise ValueError(f"Превышен лимит перенаправлений ({max_redirects})")

            if any(ord(char) <= 32 or ord(char) == 127 for char in location):
                raise ValueError("Некорректный URL перенаправления")
            next_url = urllib.parse.urljoin(url, location)
            if not next_url.lower().startswith(("http://", "https://")):
                raise ValueError(
                    "Перенаправление поддерживается только на HTTP и HTTPS"
                )

            drop_headers = set()
            if split_url(url)[:3] != split_url(next_url)[:3]:
                drop_headers.update(
                    ("host", "authorization", "proxy-authorization", "cookie")
                )
            if (resp.status_code == 303 and method != "HEAD") or (
                resp.status_code in (301, 302) and method == "POST"
            ):
                method, body = "GET", None
                drop_headers.update(
                    (
                        "content-length",
                        "content-type",
                        "content-encoding",
                        "transfer-encoding",
                    )
                )
            if headers and drop_headers:
                headers = {
                    name: value
                    for name, value in headers.items()
                    if name.lower() not in drop_headers
                }
            url = next_url

    def _send_once(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None,
        body: bytes | None,
    ) -> HttpResponse:
        scheme, host, port, target, host_header = split_url(url)

        # Автоматические заголовки по спецификации HTTP
        req_headers = {
            "Host": host_header,
            "User-Agent": "CustomHTTPClient/1.0",
            "Accept": "*/*",
            "Connection": "close",
        }
        if body is not None:
            req_headers["Content-Length"] = str(len(body))

        # Переопределение кастомными заголовками (регистронезависимо)
        if headers:
            for k, v in headers.items():
                low = k.lower()
                req_headers = {
                    orig: val
                    for orig, val in req_headers.items()
                    if orig.lower() != low
                }
                req_headers[k] = v

        # Сборка сырого запроса
        head_lines = [f"{method} {target} HTTP/1.1"]
        head_lines.extend(f"{k}: {v}" for k, v in req_headers.items())
        raw_req = "\r\n".join(head_lines).encode("latin1") + b"\r\n\r\n"
        if body:
            raw_req += body

        # Вывод curl -v (отправленный запрос)
        if self.verbose:
            print(f"* Connecting to {host}:{port}...", file=sys.stderr)
            print(f"> {method} {target} HTTP/1.1", file=sys.stderr)
            for k, v in req_headers.items():
                print(f"> {k}: {v}", file=sys.stderr)
            print(">", file=sys.stderr)
            if body:
                print(f"> [body: {len(body)} bytes]", file=sys.stderr)

        # Сокетное соединение
        raw_sock = socket.create_connection((host, port), timeout=self.timeout)
        sock: socket.socket = raw_sock
        try:
            if scheme == "https":
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            sock.sendall(raw_req)

            with sock.makefile("rb") as rfile:
                resp = parse_response(rfile, method=method)
        finally:
            sock.close()

        # Вывод curl -v (полученный ответ)
        if self.verbose:
            print(f"< HTTP/1.1 {resp.status_code} {resp.reason}", file=sys.stderr)
            for k, v in resp.raw_headers:
                print(f"< {k}: {v}", file=sys.stderr)
            print("<", file=sys.stderr)

        return resp


def build_parser() -> argparse.ArgumentParser:
    """Парсер аргументов командной строки (curl-подобный стиль)."""
    parser = argparse.ArgumentParser(
        prog="client.py",
        description="HTTP/1.1-клиент на чистых сокетах",
    )
    parser.add_argument("url", help="URL запроса (например, http://httpbin.org/get)")
    parser.add_argument(
        "-X",
        "--method",
        dest="method",
        help="Метод запроса (GET, POST, PUT, DELETE, HEAD...)",
        default=None,
    )
    parser.add_argument(
        "-d",
        "--data",
        help="Тело запроса (строка или @файл)",
        default=None,
    )
    parser.add_argument(
        "-H",
        "--header",
        dest="headers",
        action="append",
        default=[],
        help="Кастомный заголовок 'Имя: Значение' (можно указывать несколько раз)",
    )
    parser.add_argument(
        "-t",
        "--timeout",
        type=float,
        default=10.0,
        help="Таймаут ожидания в секундах (по умолчанию 10.0)",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Сохранить тело ответа в файл",
    )
    parser.add_argument(
        "-b",
        "--cookie",
        help="Cookie для отправки: 'name=val; name2=val2' или файл",
    )
    parser.add_argument(
        "-c",
        "--cookie-jar",
        help="Файл для сохранения полученных Cookie (Set-Cookie)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Вывод полного запроса и ответа (как curl -v)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)

    # Подготовка тела запроса
    body: bytes | None = None
    if args.data is not None:
        if args.data.startswith("@") and Path(args.data[1:]).is_file():
            body = Path(args.data[1:]).read_bytes()
        else:
            body = args.data.encode("utf-8")

    method = (
        args.method.upper() if args.method else ("POST" if body is not None else "GET")
    )

    # Сбор пользовательских заголовков
    user_headers: dict[str, str] = {}
    for h in args.headers:
        if ":" not in h:
            print(
                f"Ошибка: заголовок должен иметь формат 'Имя: Значение', получено {h!r}",
                file=sys.stderr,
            )
            return 1
        name, val = h.split(":", 1)
        user_headers[name.strip()] = val.strip()

    # Cookie для отправки (-b)
    if args.cookie:
        cookie_path = Path(args.cookie)
        if cookie_path.is_file():
            lines = [
                l.strip()
                for l in cookie_path.read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            user_headers["Cookie"] = "; ".join(lines)
        else:
            user_headers["Cookie"] = args.cookie

    client = HttpClient(timeout=args.timeout, verbose=args.verbose)
    try:
        resp = client.send(method, args.url, headers=user_headers, body=body)
    except Exception as exc:
        print(f"Ошибка запроса: {exc}", file=sys.stderr)
        return 1

    # Сохранение Cookie из ответа (-c)
    if args.cookie_jar:
        set_cookies = [v for k, v in resp.raw_headers if k.lower() == "set-cookie"]
        if set_cookies:
            with open(args.cookie_jar, "a", encoding="utf-8") as f:
                for sc in set_cookies:
                    f.write(sc.split(";")[0].strip() + "\n")

    # Вывод или сохранение тела (-o)
    if args.output:
        Path(args.output).write_bytes(resp.body)
    else:
        try:
            sys.stdout.write(resp.body.decode("utf-8"))
        except UnicodeDecodeError:
            sys.stdout.buffer.write(resp.body)

    return 0


if __name__ == "__main__":
    sys.exit(main())
