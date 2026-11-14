"""Тонкая обёртка для обратной совместимости импортов."""

from client import HttpClient, HttpResponse, build_parser, main, split_url

__all__ = ["HttpClient", "HttpResponse", "build_parser", "main", "split_url"]
