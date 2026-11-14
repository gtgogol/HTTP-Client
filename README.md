# HTTP-Client

Учебный HTTP/1.1-клиент из командной строки на чистых сокетах (`socket` и `ssl`) без сторонних библиотек.

## Реализованные требования

1. **CLI**: запуск через `python client.py <URL> [флаги]`.
2. **Указание URL**: позиционный аргумент.
3. **Метод запроса**: `-X` / `--method` (`GET`, `POST`, `PUT`, `DELETE`, `HEAD` и др.).
4. **Тело запроса**: `-d` / `--data` (строка или `@файл`).
5. **Авто-заголовки**: `Host`, `User-Agent`, `Accept`, `Connection: close`, `Content-Length`.
6. **Кастомные заголовки**: `-H` / `--header "Имя: Значение"`.
7. **Таймаут**: `-t` / `--timeout` (в секундах).
8. **Сохранение в файл**: `-o` / `--output <путь>`.
9. **Поддержка Cookie**: `-b` (отправка строки или файла) и `-c` (сохранение полученных `Set-Cookie` в файл).
10. **Вывод полного запроса и ответа (как `curl -v`)**: `-v` / `--verbose`.

## Быстрый старт

```bash
# Базовый GET
python client.py http://httpbin.org/get

# POST с телом и заголовком
python client.py http://httpbin.org/post -X POST -d "key=val" -H "Content-Type: application/x-www-form-urlencoded"

# Полный вывод запроса и ответа (как curl -v)
python client.py http://httpbin.org/get -v

# Таймаут и сохранение ответа в файл
python client.py http://httpbin.org/get -t 5.0 -o result.html

# Cookie (получение и отправка)
python client.py http://httpbin.org/cookies/set?token=123 -c cookies.txt
python client.py http://httpbin.org/cookies -b cookies.txt
```

## Тесты

```bash
python -m pytest
```
