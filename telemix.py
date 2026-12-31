#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
telemix.py — Telemix: сам собирает плейлист RU-каналов с программой передач.

Запуск программы; весь код лежит в папке tmx/:
  base      пути, настройки, вывод        channels  фильтры, дубли, выбор потоков
  playlist  плейлисты, имена, категории   epg       программа передач
  stream    проверка потоков              publish   публикация и отчёты
  health    токены, зависания, стабильность
  sources   источники и m3u.su            finder    поиск новых источников
  cli       команды

Команды для людей: telemix playlist-update | full-update | status | time
(служебные, для установщика: _find-sources и др.)
Только стандартная библиотека Python 3.8+.
"""
import sys

from tmx.cli import main

if __name__ == "__main__":
    sys.exit(main())
