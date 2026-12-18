# -*- coding: utf-8 -*-
"""Calido Coffee 2.2.3 — backend (Bothost / SQLite, security-hardened + diagnostics & safe storage auto-recovery). Python 3.10+; SQLite WAL; one polling instance.
Existing dependencies: pyTelegramBotAPI, Flask, Flask-Cors, waitress.
No automatic refunds or payment creation via the direct YooKassa API.
"""
import os
import json
import hmac
import html
import hashlib
import secrets
import uuid
import time
import threading
import logging
import re
import base64
import ipaddress
from collections import OrderedDict, deque
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl, urlencode, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import sqlite3
import errno
try:
    import fcntl
except ImportError:
    fcntl = None
import telebot
from telebot import apihelper
from telebot.types import WebAppInfo, LabeledPrice, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove, MenuButtonWebApp, MenuButtonDefault
from flask import Flask, request, jsonify, g
from flask_cors import CORS
from werkzeug.exceptions import HTTPException
from waitress import serve

# === НАСТРОЙКИ И СЕКРЕТЫ (Bothost Environment Variables) ===
TOKEN = os.environ.get('BOT_TOKEN', '')
PAYMENT_TOKEN = os.environ.get('PAYMENT_TOKEN', '')
ADMIN_ID = int(os.environ.get('ADMIN_ID', '0'))
BARISTA_CHAT_ID = int(os.environ.get('BARISTA_CHAT_ID', '0'))
BARISTA_USER_IDS = {int(x.strip()) for x in os.environ.get('BARISTA_USER_IDS', '').split(',') if x.strip()}
DB_PATH = os.environ.get('DB_PATH', '/app/data/calido.db').strip() or '/app/data/calido.db'
YOOKASSA_SHOP_ID = os.environ.get('YOOKASSA_SHOP_ID', '').strip()
YOOKASSA_SECRET_KEY = os.environ.get('YOOKASSA_SECRET_KEY', '').strip()
YOOKASSA_VAT_CODE = int(os.environ.get('YOOKASSA_VAT_CODE', '1'))
# Optional maintenance switch. Existing payments and notices continue to be processed.
ORDERS_ENABLED = os.environ.get('ORDERS_ENABLED', '1') == '1'
# Trust proxy headers (X-Real-IP / X-Forwarded-For) only when remote_addr is a private/loopback proxy IP.
TRUST_PROXY = os.environ.get('TRUST_PROXY', os.environ.get('TRUST_RAILWAY_PROXY', '1')) == '1'
# Увеличивайте версию при публикации нового index.html (после успешной GitHub Pages).
MINI_APP_VERSION = '42'
MENU_URL = 'https://calidocoffee.github.io/calido-menu/?v=' + MINI_APP_VERSION
FRONTEND_ORIGIN = 'https://calidocoffee.github.io'
SARATOV_TZ = timezone(timedelta(hours=4))
DB_MIN, DB_MAX = 1, 10
DB_CONNECT_TIMEOUT, DB_WAIT = 5, 2
INVOICE_TTL = 900
UNPAID_RETENTION = 3600
AUTH_MAX_AGE = 900
SESSION_IDLE = 7200
SESSION_MAX = 43200
STOPLIST_CACHE_TTL = 10
RECONCILE_INTERVAL = 600
SYSTEM_ALERT_INTERVAL = 6 * 3600
POLL_LOCK_RETRY = 3
OUTBOX_IDLE_STEPS = (2,5,10,20,30)
SCHEDULER_IDLE = 15
OUTBOX_WAKE = threading.Event()
SCHEDULER_WAKE = threading.Event()
DISK_FAULT = threading.Event()
_disk_fault_lock = threading.Lock()
_last_disk_fault_ts = 0.
_last_disk_fault_reason = ''
_storage_recovery_streak = 0
STORAGE_RECOVERY_CHECKS = 3
STORAGE_RECOVERY_MIN_QUIET = 60
STORAGE_RECOVERY_UNLOCK_QUIET = 150
STORAGE_AUTO_RESUME_MAX_24H = 2
STORAGE_PROBE_BYTES = 1024 * 1024
STORAGE_MIN_FREE_BYTES = 100 * 1024 * 1024
ERROR_DEDUP_SEC = 60
TX_EVENTS = threading.local()
STORAGE_FRESH = 3600
# Stable per bot ID, including across token rotations; separate from existing transaction locks.
POLL_LOCK_KEY = int.from_bytes(hashlib.sha256(('calido-poll-v1:'+TOKEN.split(':',1)[0]).encode()).digest()[:8], 'big', signed=True)
# === ЛИМИТЫ ЗАКАЗА: единицы, рубли ===
MAX_CART_POSITIONS = 20
MAX_ITEM_QUANTITY = 10
MAX_DRINKS_QUANTITY = 15
MAX_FOOD_QUANTITY = 10
MAX_TOTAL_QUANTITY = 20
MAX_ORDER_SUM = 20000
LIMITS = dict(positions=MAX_CART_POSITIONS, per_item=MAX_ITEM_QUANTITY,
              drinks=MAX_DRINKS_QUANTITY, food=MAX_FOOD_QUANTITY,
              total=MAX_TOTAL_QUANTITY, sum=MAX_ORDER_SUM)
# === ГРАФИК И НОРМАТИВЫ (локальное время Саратова, минуты) ===
SCHEDULE = {'weekday': {'drinks_open': 450, 'drinks_close': 1260, 'kitchen_open': 450, 'kitchen_close': 885},
            'weekend': {'drinks_open': 480, 'drinks_close': 1260, 'kitchen_open': 540, 'kitchen_close': 900}}
# Верхняя граница количества, минуты; для 0 позиций — 0 минут.
PREP = {'fast': [(2,5),(4,7),(7,10),(10,15),(15,20)],
        'regular': [(1,7),(3,12),(4,20),(7,25),(10,30),(15,40)],
        'food': [(1,12),(2,17),(4,20),(7,30),(10,40)]}
SYRUP_PRICE = 30
PORRIDGE_ALT_MILK_PRICE = 100
ALT_MILK_PRICES = {'200 мл':80,'300 мл':100,'400 мл':120}
HAS_ALT_MILK = {'m1','m2','m7','nc1','nc4'}
HAS_SYRUP_LIST = {'m1','m2','m7','b1','b7','nc1','nc4','nc5'}
HAS_BUMBLE_MODS = {'b2','b3','nc2','nc3'}
HAS_CINNAMON = {'m1','m2','m7','b1','nc1','m4'}
DRINK_CATEGORIES = {'seasonal','milk','black','not-coffee'}
FAST_DRINK_IDS = {'s1','s2','s3','b1','b5','b6'}
HAS_EGG_CHOICE = {'hb1','hb3'}
EGG_CHOICES = ['Глазунья','Омлет']
PORRIDGE_IDS = {'sb1','sb5','sb8'}
MILK_LIST = ['Обычное','Кокосовое','Банановое','Миндальное','Безлактозное']
SYRUPS_LIST = ['Без сиропа','Корица','Малина','Миндаль','Имбирный пряник','Обжаренный лесной орех','Фисташка','Вишня','Ваниль','Соленая карамель','Кокос','Лесной орех','Карамель','Лаванда','Груша','Клубника','Черника','Зеленое яблоко','Грецкий орех','Темный шоколад','Персик','Белый шоколад','Апельсин','Слива','Каштан','Тыква']
BUMBLE_SYRUPS = ['С сиропом','Без сиропа']
BUMBLE_TEMPS = ['Горячий','Со льдом','Без льда']
CATEGORY_LABELS = {'seasonal':'❄️ Сезонное меню','milk':'🥛 С молоком','black':'☕️ Черный','not-coffee':'🍵 Не кофе','hearty-bf':'🍳 Сытные завтраки','sweet-bf':'🥞 Сладкие завтраки','pasta':'🍝 Паста','salads':'🥗 Салаты'}
SWEET_ADDONS = {'Сметана 50 г':50,'Ежевичный соус 50 г':50,'Манговое конфи 50 г':50,'Молоко сгущенное 50 г':50}
# === ДОБАВКИ: строго для конкретного товара ===
CUSTOM_ADDONS_BY_PROD = {
    'hb1': {'Охотничья колбаска 60 г':120,'Бриошь 50 г':30,'Бекон 30 г':50},
    'hb2': {'Креветки 50 г':150}, 'hb3': {'Лосось 40 г':150,'Бриошь 50 г':30},
    'hb7': {'Креветки 50 г':150,'Бекон 30 г':50,'Бриошь 50 г':30},
    'hb15': {'Бриошь 50 г':30}, 'p1': {'Креветки 50 г':150},
    'sa2': {'Креветки 50 г':150}, 'sa3': {'Креветки 50 г':150},
}
# === ЕДИНЫЙ КАТАЛОГ: ЦЕНЫ, СОСТАВ, КБЖУ, ФОТО ===
# Меняйте цену в соответствующей паре (объём, цена в рублях).
MENU_CATALOG = {
    's1': {
        "title": 'Фильтр «Золотой снитч»', "category": 'seasonal', "variants": [('200 мл', 260), ('300 мл', 300)],
        "desc": 'Фильтр-кофе с мандарином',
        "comp": 'Черный фильтр-кофе, мандариновая основа',
        "kbju": 'КБЖУ на 100 мл: 26 ккал | Б: 0.2 | Ж: 0.1 | У: 6.1',
        "img": 'https://images.unsplash.com/photo-1514432324607-a09d9b4aefdd?w=400&q=80',
    },
    's2': {
        "title": 'Фильтр «Кубок огня»', "category": 'seasonal', "variants": [('200 мл', 270), ('300 мл', 310)],
        "desc": 'Фильтр кофе с барбарисом, специями и вишневой пенкой',
        "comp": 'Черный фильтр-кофе, основа барбарис, специи, вишневая пенка',
        "kbju": 'КБЖУ на 100 мл: 35 ккал | Б: 0.4 | Ж: 0.3 | У: 7.6',
        "img": 'https://images.unsplash.com/photo-1514432324607-a09d9b4aefdd?w=400&q=80',
    },
    's3': {
        "title": 'Американо «Запретный лес»', "category": 'seasonal', "variants": [('200 мл', 260), ('300 мл', 310)],
        "desc": 'Американо с северными ягодами и хвойными нотами',
        "comp": 'Эспрессо, вода, северные ягоды, хвойный экстракт',
        "kbju": 'КБЖУ на 100 мл: 24 ккал | Б: 0.2 | Ж: 0.1 | У: 5.6',
        "img": 'https://images.unsplash.com/photo-1551030173-122aabc4489c?w=400&q=80',
    },
    's4': {
        "title": 'Капучино «Хогсмид»', "category": 'seasonal', "variants": [('200 мл', 255), ('300 мл', 300)],
        "desc": 'Капучино с корицей и имбирным пряником',
        "comp": 'Эспрессо, молоко, сироп имбирный пряник, корица',
        "kbju": 'КБЖУ на 100 мл: 66 ккал | Б: 2.5 | Ж: 2.7 | У: 8.2',
        "img": 'https://images.unsplash.com/photo-1572442388796-11668a67e53d?w=400&q=80',
    },
    's5': {
        "title": 'Латте «Сладкое королевство»', "category": 'seasonal', "variants": [('300 мл', 285), ('400 мл', 320)],
        "desc": 'Латте с халвой и ванилью',
        "comp": 'Эспрессо, молоко, халва, ваниль',
        "kbju": 'КБЖУ на 100 мл: 78 ккал | Б: 2.6 | Ж: 3.4 | У: 9.2',
        "img": 'https://images.unsplash.com/photo-1509042239860-f550ce710b93?w=400&q=80',
    },
    's6': {
        "title": 'Раф «Сливочное пиво»', "category": 'seasonal', "variants": [('300 мл', 350), ('400 мл', 385)],
        "desc": 'Раф с солью и вкусом сливочной ириски',
        "comp": 'Эспрессо, сливки, молоко, карамельно-ирисочная основа, морская соль',
        "kbju": 'КБЖУ на 100 мл: 118 ккал | Б: 2.5 | Ж: 6.4 | У: 12.4',
        "img": 'https://images.unsplash.com/photo-1559525839-b184a4d698c7?w=400&q=80',
    },
    's7': {
        "title": 'Чай «Зелье удачи»', "category": 'seasonal', "variants": [('300 мл', 385)],
        "desc": 'Чай из облепихи с мандарином и хвойными нотами',
        "comp": 'Облепиха, мандарин, хвойный экстракт, вода',
        "kbju": 'КБЖУ на 100 мл: 38 ккал | Б: 0.3 | Ж: 0.5 | У: 8.1',
        "img": 'https://images.unsplash.com/photo-1515823662972-da6a2e4d3002?w=400&q=80',
    },
    'm1': {
        "title": 'Капучино', "category": 'milk', "variants": [('200 мл', 240), ('300 мл', 280), ('400 мл', 350)],
        "desc": 'Классический кофейный напиток с балансом эспрессо и бархатистой молочной пены.',
        "comp": 'Эспрессо, молоко',
        "kbju": 'КБЖУ на 100 мл: 52 ккал | Б: 2.6 | Ж: 2.8 | У: 4.2',
        "img": 'https://images.unsplash.com/photo-1572442388796-11668a67e53d?w=400&q=80',
    },
    'm2': {
        "title": 'Латте', "category": 'milk', "variants": [('300 мл', 260), ('400 мл', 290)],
        "desc": 'Мягкий молочный кофе с воздушным слоем пены.',
        "comp": 'Эспрессо, молоко',
        "kbju": 'КБЖУ на 100 мл: 56 ккал | Б: 2.8 | Ж: 3.0 | У: 4.5',
        "img": 'https://images.unsplash.com/photo-1561882468-9110e03e0f78?w=400&q=80',
    },
    'm3': {
        "title": 'Раф арахис', "category": 'milk', "variants": [('200 мл', 350), ('300 мл', 410)],
        "desc": 'Сливочно-кофейный десертный напиток с густой арахисовой пастой.',
        "comp": 'Эспрессо, сливки, молоко, арахисовая паста',
        "kbju": 'КБЖУ на 100 мл: 135 ккал | Б: 3.8 | Ж: 8.5 | У: 10.4',
        "img": 'https://images.unsplash.com/photo-1559525839-b184a4d698c7?w=400&q=80',
    },
    'm4': {
        "title": 'Раф классика', "category": 'milk', "variants": [('300 мл', 310), ('400 мл', 340)],
        "desc": 'Взбитые паром сливки с эспрессо и нежной ванильной сладостью.',
        "comp": 'Эспрессо, сливки 10%, ванильный сахар',
        "kbju": 'КБЖУ на 100 мл: 110 ккал | Б: 2.6 | Ж: 6.8 | У: 9.5',
        "img": 'https://images.unsplash.com/photo-1559525839-b184a4d698c7?w=400&q=80',
    },
    'm5': {
        "title": 'Раф марципан', "category": 'milk', "variants": [('200 мл', 370), ('300 мл', 410)],
        "desc": 'Бархатистый раф с ярким миндально-марципановым вкусом.',
        "comp": 'Эспрессо, сливки, марципановая основа',
        "kbju": 'КБЖУ на 100 мл: 118 ккал | Б: 2.7 | Ж: 6.9 | У: 11.2',
        "img": 'https://images.unsplash.com/photo-1559525839-b184a4d698c7?w=400&q=80',
    },
    'm6': {
        "title": 'Раф фисташка', "category": 'milk', "variants": [('200 мл', 390), ('300 мл', 430)],
        "desc": 'Нежный сливочный раф с натуральной фисташковой пастой.',
        "comp": 'Эспрессо, сливки, фисташковая паста',
        "kbju": 'КБЖУ на 100 мл: 128 ккал | Б: 3.2 | Ж: 7.8 | У: 10.8',
        "img": 'https://images.unsplash.com/photo-1559525839-b184a4d698c7?w=400&q=80',
    },
    'm7': {
        "title": 'Флэт уайт', "category": 'milk', "variants": [('200 мл', 260)],
        "desc": 'Насыщенный кофейный вкус на основе двойного эспрессо и тонкого слоя молока.',
        "comp": 'Двойной эспрессо, молоко',
        "kbju": 'КБЖУ на 100 мл: 48 ккал | Б: 2.5 | Ж: 2.6 | У: 3.9',
        "img": 'https://images.unsplash.com/photo-1557006021-b85faa2bc5e2?w=400&q=80',
    },
    'b1': {
        "title": 'Американо', "category": 'black', "variants": [('200 мл', 230), ('300 мл', 260), ('400 мл', 290)],
        "desc": 'Классический черный кофе на основе эспрессо и горячей воды.',
        "comp": 'Эспрессо, вода',
        "kbju": 'КБЖУ на 100 мл: 2 ккал | Б: 0.1 | Ж: 0 | У: 0.3',
        "img": 'https://images.unsplash.com/photo-1551030173-122aabc4489c?w=400&q=80',
    },
    'b2': {
        "title": 'Бамбл апельсин на соке', "category": 'black', "variants": [('300 мл', 350), ('400 мл', 390)],
        "desc": 'Слоеный кофейный напиток с апельсиновым соком и карамелью.',
        "comp": 'Эспрессо, апельсиновый сок, сироп',
        "kbju": 'КБЖУ на 100 мл: 45 ккал | Б: 0.5 | Ж: 0.1 | У: 10.6',
        "img": 'https://images.unsplash.com/photo-1461023058943-07fcbe16d735?w=400&q=80',
    },
    'b3': {
        "title": 'Бамбл апельсин на фреше', "category": 'black', "variants": [('300 мл', 430), ('400 мл', 490)],
        "desc": 'Яркий бамбл на свежевыжатом апельсиновом фреше и шоте эспрессо.',
        "comp": 'Эспрессо, апельсиновый фреш, сироп',
        "kbju": 'КБЖУ на 100 мл: 48 ккал | Б: 0.7 | Ж: 0.2 | У: 11.0',
        "img": 'https://images.unsplash.com/photo-1461023058943-07fcbe16d735?w=400&q=80',
    },
    'b4': {
        "title": 'Бамбл гранатовый', "category": 'black', "variants": [('300 мл', 390)],
        "desc": 'Терпкий баланс гранатового сока и насыщенного эспрессо.',
        "comp": 'Эспрессо, гранатовый сок, сироп',
        "kbju": 'КБЖУ на 100 мл: 52 ккал | Б: 0.3 | Ж: 0.1 | У: 12.5',
        "img": 'https://images.unsplash.com/photo-1461023058943-07fcbe16d735?w=400&q=80',
    },
    'b5': {
        "title": 'Фильтр', "category": 'black', "variants": [('200 мл', 220), ('300 мл', 260)],
        "desc": 'Чистый черный кофе альтернативного заваривания из отборного зерна.',
        "comp": 'Зерновой кофе свежей обжарки, вода',
        "kbju": 'КБЖУ на 100 мл: 2 ккал | Б: 0.2 | Ж: 0 | У: 0.2',
        "img": 'https://images.unsplash.com/photo-1514432324607-a09d9b4aefdd?w=400&q=80',
    },
    'b6': {
        "title": 'Эспрессо', "category": 'black', "variants": [('36 мл', 190)],
        "desc": 'Плотное сердце кофейной классики.',
        "comp": '100% арабика свежей обжарки, вода',
        "kbju": 'КБЖУ на порцию: 4 ккал | Б: 0.2 | Ж: 0.1 | У: 0.5',
        "img": 'https://images.unsplash.com/photo-1510591509098-f4fdc6d0ff04?w=400&q=80',
    },
    'b7': {
        "title": 'Эспрессо-тоник', "category": 'black', "variants": [('300 мл', 340), ('400 мл', 390)],
        "desc": 'Освежающий микс сухого индиан-тоника и двойного эспрессо.',
        "comp": 'Эспрессо, тоник, лед',
        "kbju": 'КБЖУ на 100 мл: 34 ккал | Б: 0.1 | Ж: 0 | У: 8.5',
        "img": 'https://images.unsplash.com/photo-1461023058943-07fcbe16d735?w=400&q=80',
    },
    'nc1': {
        "title": 'Какао', "category": 'not-coffee', "variants": [('200 мл', 310), ('300 мл', 360)],
        "desc": 'Насыщенный согревающий шоколадный напиток на молоке.',
        "comp": 'Натуральный какао-порошок, молоко',
        "kbju": 'КБЖУ на 100 мл: 84 ккал | Б: 3.4 | Ж: 3.6 | У: 9.8',
        "img": 'https://images.unsplash.com/photo-1542990253-0d0f5be5f0ed?w=400&q=80',
    },
    'nc2': {
        "title": 'Матча-апельсин', "category": 'not-coffee', "variants": [('300 мл', 370)],
        "desc": 'Тонизирующий японский чай матча в сочетании с апельсиновым соком.',
        "comp": 'Чай матча, апельсиновый сок',
        "kbju": 'КБЖУ на 100 мл: 42 ккал | Б: 0.6 | Ж: 0.1 | У: 9.8',
        "img": 'https://images.unsplash.com/photo-1515823662972-da6a2e4d3002?w=400&q=80',
    },
    'nc3': {
        "title": 'Матча-апельсин фреш', "category": 'not-coffee', "variants": [('300 мл', 470)],
        "desc": 'Японский зеленый чай матча на свежевыжатом апельсиновом фреше.',
        "comp": 'Чай матча, апельсиновый фреш',
        "kbju": 'КБЖУ на 100 мл: 45 ккал | Б: 0.8 | Ж: 0.2 | У: 10.2',
        "img": 'https://images.unsplash.com/photo-1515823662972-da6a2e4d3002?w=400&q=80',
    },
    'nc4': {
        "title": 'Матча-латте', "category": 'not-coffee', "variants": [('200 мл', 270), ('300 мл', 310)],
        "desc": 'Мягкий напиток из японского пудрового зеленого чая со взбитым молоком.',
        "comp": 'Чай матча, молоко',
        "kbju": 'КБЖУ на 100 мл: 54 ккал | Б: 3.0 | Ж: 2.8 | У: 4.4',
        "img": 'https://images.unsplash.com/photo-1515823662972-da6a2e4d3002?w=400&q=80',
    },
    'nc5': {
        "title": 'Матча-тоник', "category": 'not-coffee', "variants": [('300 мл', 310), ('400 мл', 350)],
        "desc": 'Бодрящий прохладный напиток с чаем матча и классическим тоником.',
        "comp": 'Чай матча, тоник, лед',
        "kbju": 'КБЖУ на 100 мл: 35 ккал | Б: 0.3 | Ж: 0 | У: 8.4',
        "img": 'https://images.unsplash.com/photo-1515823662972-da6a2e4d3002?w=400&q=80',
    },
    'nc6': {
        "title": 'Молочный коктейль ваниль', "category": 'not-coffee', "variants": [('300 мл', 380), ('400 мл', 430)],
        "desc": 'Густой классический милкшейк со сливочным пломбиром и ванилью.',
        "comp": 'Молоко, сливочное мороженое, ваниль',
        "kbju": 'КБЖУ на 100 мл: 125 ккал | Б: 3.1 | Ж: 6.4 | У: 14.2',
        "img": 'https://images.unsplash.com/photo-1572490122747-3968b75cc699?w=400&q=80',
    },
    'nc7': {
        "title": 'Молочный коктейль шоколад', "category": 'not-coffee', "variants": [('300 мл', 380), ('400 мл', 430)],
        "desc": 'Насыщенный шоколадный милкшейк со сливочным мороженым.',
        "comp": 'Молоко, мороженое, шоколадный топпинг',
        "kbju": 'КБЖУ на 100 мл: 138 ккал | Б: 3.4 | Ж: 6.8 | У: 16.5',
        "img": 'https://images.unsplash.com/photo-1572490122747-3968b75cc699?w=400&q=80',
    },
    'nc8': {
        "title": 'Молочный коктейль ягоды', "category": 'not-coffee', "variants": [('300 мл', 390), ('400 мл', 440)],
        "desc": 'Нежный сливочный коктейль со спелыми ягодами.',
        "comp": 'Молоко, мороженое, ягодное пюре',
        "kbju": 'КБЖУ на 100 мл: 122 ккал | Б: 2.9 | Ж: 5.8 | У: 15.1',
        "img": 'https://images.unsplash.com/photo-1572490122747-3968b75cc699?w=400&q=80',
    },
    'nc9': {
        "title": 'Смузи зелёный', "category": 'not-coffee', "variants": [('300 мл', 420), ('400 мл', 460)],
        "desc": 'Витаминный густой смузи из зеленых фруктов и зелени.',
        "comp": 'Яблоко, банан, шпинат, киви',
        "kbju": 'КБЖУ на 100 мл: 58 ккал | Б: 0.9 | Ж: 0.3 | У: 13.2',
        "img": 'https://images.unsplash.com/photo-1610970881699-44a5587cabec?w=400&q=80',
    },
    'nc10': {
        "title": 'Смузи клубника-банан', "category": 'not-coffee', "variants": [('300 мл', 420), ('400 мл', 460)],
        "desc": 'Классическое сочетание спелой клубники и сладкого банана.',
        "comp": 'Клубника, банан, сок',
        "kbju": 'КБЖУ на 100 мл: 64 ккал | Б: 0.8 | Ж: 0.2 | У: 14.8',
        "img": 'https://images.unsplash.com/photo-1505252585461-04db1eb84625?w=400&q=80',
    },
    'nc11': {
        "title": 'Смузи ягодный', "category": 'not-coffee', "variants": [('300 мл', 420), ('400 мл', 460)],
        "desc": 'Густой освежающий микс лесных и садовых ягод.',
        "comp": 'Малина, черная смородина, клубника, банан',
        "kbju": 'КБЖУ на 100 мл: 61 ккал | Б: 0.7 | Ж: 0.2 | У: 14.0',
        "img": 'https://images.unsplash.com/photo-1505252585461-04db1eb84625?w=400&q=80',
    },
    'hb1': {
        "title": 'Английский завтрак', "category": 'hearty-bf', "variants": [('', 610)],
        "desc": '435 г',
        "comp": 'Яйцо, бриошь, охотничья колбаска, белая фасоль в томатном соусе, огурец, бекон, томаты черри, кисло-сладкий соус, лимонный сок',
        "kbju": 'Порция 435 г: 931 ккал | Б: 30 | Ж: 82.2 | У: 18.7',
        "img": 'https://images.unsplash.com/photo-1533089860892-a7c6f0a88666?w=400&q=80',
    },
    'hb2': {
        "title": 'Белковый омлет с креветками', "category": 'hearty-bf', "variants": [('', 650)],
        "desc": '130 г',
        "comp": 'Яйцо, тигровые креветки, томаты черри, авокадо хасс',
        "kbju": 'Порция 130 г: 257 ккал | Б: 23.4 | Ж: 16.4 | У: 4.7',
        "img": 'https://images.unsplash.com/photo-1510693206972-df098062cb71?w=400&q=80',
    },
    'hb3': {
        "title": 'Дальневосточный завтрак', "category": 'hearty-bf', "variants": [('', 810)],
        "desc": '260 г',
        "comp": 'Яйцо, бриошь, томаты черри, лосось, творожный сыр, красная икра, сливочное масло, сыр фета, зелень, сливки',
        "kbju": 'Порция 260 г: 790 ккал | Б: 28.1 | Ж: 73.3 | У: 4.9',
        "img": 'https://images.unsplash.com/photo-1525351484163-7529414344d8?w=400&q=80',
    },
    'hb4': {
        "title": 'Зеленый омлет с сыром фета', "category": 'hearty-bf', "variants": [('', 390)],
        "desc": '140 г',
        "comp": 'Яйцо, огурец, шпинат, сыр фета, сельдерей, авокадо хасс',
        "kbju": 'Порция 140 г: 258 ккал | Б: 16.8 | Ж: 19 | У: 6.2',
        "img": 'https://images.unsplash.com/photo-1510693206972-df098062cb71?w=400&q=80',
    },
    'hb5': {
        "title": 'Блинчики с курицей', "category": 'hearty-bf', "variants": [('', 450)],
        "desc": '210 г',
        "comp": 'Куриное филе, пшеничная мука, яйцо, молоко, дижонская горчица, каперсы, соус с тунцом, чеснок, паприка, лимонный сок',
        "kbju": 'Порция 210 г: 676 ккал | Б: 23.9 | Ж: 53.3 | У: 23.9',
        "img": 'https://images.unsplash.com/photo-1519676867240-f03562e64548?w=400&q=80',
    },
    'hb6': {
        "title": 'Блинчики с лососем', "category": 'hearty-bf', "variants": [('', 580)],
        "desc": '220 г',
        "comp": 'Творожный сыр, лосось, пшеничная мука, молоко, яйцо',
        "kbju": 'Порция 220 г: 444 ккал | Б: 20.9 | Ж: 28.4 | У: 24.2',
        "img": 'https://images.unsplash.com/photo-1519676867240-f03562e64548?w=400&q=80',
    },
    'hb7': {
        "title": 'Скрембл с креветками и беконом', "category": 'hearty-bf', "variants": [('', 790)],
        "desc": '400 г',
        "comp": 'Яйцо, бекон, тигровые креветки, бриошь, вяленые томаты, петрушка, лимонный сок, сливки',
        "kbju": 'Порция 400 г: 1048 ккал | Б: 32 | Ж: 90.8 | У: 30',
        "img": 'https://images.unsplash.com/photo-1525351484163-7529414344d8?w=400&q=80',
    },
    'hb9': {
        "title": 'Драники с лососем', "category": 'hearty-bf', "variants": [('', 630)],
        "desc": '260 г',
        "comp": 'Картофель, лосось, творожный сыр, яйцо, укроп, кукурузный крахмал',
        "kbju": 'Порция 260 г: 546 ккал | Б: 26 | Ж: 32.8 | У: 34.3',
        "img": 'https://images.unsplash.com/photo-1541519227354-08fa5d50c44d?w=400&q=80',
    },
    'hb10': {
        "title": 'Драники с курицей в сливочном соусе', "category": 'hearty-bf', "variants": [('', 490)],
        "desc": '220 г',
        "comp": 'Картофель, куриное филе, сливки, яйцо, укроп, чеснок, паприка, кукурузный крахмал',
        "kbju": 'Порция 220 г: 385 ккал | Б: 27.3 | Ж: 15 | У: 33.4',
        "img": 'https://images.unsplash.com/photo-1541519227354-08fa5d50c44d?w=400&q=80',
    },
    'hb11': {
        "title": 'Круассан с курицей и скремблом', "category": 'hearty-bf', "variants": [('', 530)],
        "desc": '195 г',
        "comp": 'Круассан, куриное филе, яйцо, томаты черри, огурец, дижонская горчица, каперсы, соус с тунцом, чеснок, паприка, лимонный сок',
        "kbju": 'Порция 195 г: 460 ккал | Б: 18.5 | Ж: 29.1 | У: 29.8',
        "img": 'https://images.unsplash.com/photo-1555507036-ab1f4038808a?w=400&q=80',
    },
    'hb12': {
        "title": 'Круассан с лососем и творожным сыром', "category": 'hearty-bf', "variants": [('', 650)],
        "desc": '160 г',
        "comp": 'Круассан, лосось, творожный сыр, яйцо, авокадо хасс, огурец, сыр фета, зелень, сливки',
        "kbju": 'Порция 160 г: 370 ккал | Б: 16 | Ж: 23.7 | У: 22.4',
        "img": 'https://images.unsplash.com/photo-1555507036-ab1f4038808a?w=400&q=80',
    },
    'hb13': {
        "title": 'Оладьи из цукини с запеченной курицей', "category": 'hearty-bf', "variants": [('', 510)],
        "desc": '165 г',
        "comp": 'Цукини, куриное филе, сметана, пшеничная мука, яйцо, дижонская горчица, каперсы, соус с тунцом, чеснок, паприка, лимонный сок',
        "kbju": 'Порция 165 г: 462 ккал | Б: 19.6 | Ж: 36.1 | У: 15.2',
        "img": 'https://images.unsplash.com/photo-1541519227354-08fa5d50c44d?w=400&q=80',
    },
    'hb14': {
        "title": 'Оладьи из цукини с пряной сметаной', "category": 'hearty-bf', "variants": [('', 460)],
        "desc": '140 г',
        "comp": 'Цукини, сметана, яйцо, пшеничная мука, чеснок, укроп, петрушка',
        "kbju": 'Порция 140 г: 329 ккал | Б: 13.6 | Ж: 23.4 | У: 15.8',
        "img": 'https://images.unsplash.com/photo-1541519227354-08fa5d50c44d?w=400&q=80',
    },
    'hb15': {
        "title": 'Скрембл с запеченной курицей в сливочном соусе', "category": 'hearty-bf', "variants": [('', 610)],
        "desc": '185 г',
        "comp": 'Яйцо, куриное филе, томаты черри, авокадо хасс, сливки, чеснок, паприка',
        "kbju": 'Порция 185 г: 574 ккал | Б: 24.2 | Ж: 50.1 | У: 6.3',
        "img": 'https://images.unsplash.com/photo-1525351484163-7529414344d8?w=400&q=80',
    },
    'hb16': {
        "title": 'Омлет с хрустящей курочкой', "category": 'hearty-bf', "variants": [('', 510)],
        "desc": '284 г',
        "comp": 'Яйцо, куриное филе в хрустящей панировке, томаты черри, сливки, паприка',
        "kbju": 'Порция 284 г: 531 ккал | Б: 29.3 | Ж: 38.9 | У: 11.4',
        "img": 'https://images.unsplash.com/photo-1510693206972-df098062cb71?w=400&q=80',
    },
    'hb8': {
        "title": 'Сырник классический, 1 шт', "category": 'sweet-bf', "variants": [('', 100)],
        "desc": '42 г',
        "comp": 'Творог 9%, яйцо, манная крупа, сахар, ванилин',
        "kbju": 'Порция 42 г: 50 ккал | Б: 2.8 | Ж: 2.9 | У: 2.9',
        "img": 'https://images.unsplash.com/photo-1565299543923-37dd37887442?w=400&q=80',
    },
    'sb1': {
        "title": 'Бельгийская рисовая каша', "category": 'sweet-bf', "variants": [('', 350)],
        "desc": '340 г',
        "comp": 'Рисовая крупа, молоко, сливки, сливочное масло, тростниковый сахар, свежая клубника, голубика',
        "kbju": 'Порция 340 г: 575 ккал | Б: 6.8 | Ж: 18.4 | У: 93.2',
        "img": 'https://images.unsplash.com/photo-1517673132405-a56a62b18caf?w=400&q=80',
    },
    'sb2': {
        "title": 'Блинчики креп-сюзетт', "category": 'sweet-bf', "variants": [('', 400)],
        "desc": '220 г',
        "comp": 'Пшеничная мука, молоко, яйцо, апельсин, сливочное масло',
        "kbju": 'Порция 220 г: 429 ккал | Б: 7.9 | Ж: 24.9 | У: 44.2',
        "img": 'https://images.unsplash.com/photo-1519676867240-f03562e64548?w=400&q=80',
    },
    'sb3': {
        "title": 'Блинчики с крем-чизом и ежевичным соусом', "category": 'sweet-bf', "variants": [('', 410)],
        "desc": '230 г',
        "comp": 'Пшеничная мука, молоко, яйцо, творожный сыр, сливки, ежевика, сахарная пудра',
        "kbju": 'Порция 230 г: 469 ккал | Б: 10.1 | Ж: 23.5 | У: 52',
        "img": 'https://images.unsplash.com/photo-1519676867240-f03562e64548?w=400&q=80',
    },
    'sb4': {
        "title": 'Креп-паста с пломбиром', "category": 'sweet-bf', "variants": [('', 530)],
        "desc": '280 г',
        "comp": 'Пшеничная мука, молоко, яйцо, мороженое пломбир, ежевика, голубика',
        "kbju": 'Порция 280 г: 557 ккал | Б: 12 | Ж: 25.5 | У: 68.9',
        "img": 'https://images.unsplash.com/photo-1519676867240-f03562e64548?w=400&q=80',
    },
    'sb5': {
        "title": 'Пшенная каша на топленом молоке с ягодами', "category": 'sweet-bf', "variants": [('', 390)],
        "desc": '316 г',
        "comp": 'Пшено, топленое молоко, сливки, сливочное масло, свежая клубника, голубика',
        "kbju": 'Порция 316 г: 452 ккал | Б: 8.5 | Ж: 20.2 | У: 58.5',
        "img": 'https://images.unsplash.com/photo-1517673132405-a56a62b18caf?w=400&q=80',
    },
    'sb6': {
        "title": 'Сырники с крем-брюле', "category": 'sweet-bf', "variants": [('', 390)],
        "desc": '175 г',
        "comp": 'Творог 9%, творожный сыр, вареная сгущенка, сливки, яйцо, манная крупа, сахар, ванилин',
        "kbju": 'Порция 175 г: 495 ккал | Б: 22.4 | Ж: 31.5 | У: 29.4',
        "img": 'https://images.unsplash.com/photo-1565299543923-37dd37887442?w=400&q=80',
    },
    'sb7': {
        "title": 'Сырники с крем-чизом и манговым конфи', "category": 'sweet-bf', "variants": [('', 410)],
        "desc": '205 г',
        "comp": 'Творог 9%, творожный сыр, манговое конфи, сливки, яйцо, манная крупа, сахар, ванилин',
        "kbju": 'Порция 205 г: 541 ккал | Б: 22.4 | Ж: 32.2 | У: 40.2',
        "img": 'https://images.unsplash.com/photo-1565299543923-37dd37887442?w=400&q=80',
    },
    'sb8': {
        "title": 'Шоколадная овсянка с бананом', "category": 'sweet-bf', "variants": [('', 350)],
        "desc": '285 г',
        "comp": 'Овсяные хлопья, молоко, банан, какао, заменитель сахара',
        "kbju": 'Порция 285 г: 217 ккал | Б: 8.8 | Ж: 6 | У: 29.9',
        "img": 'https://images.unsplash.com/photo-1517673132405-a56a62b18caf?w=400&q=80',
    },
    'p1': {
        "title": 'Паста с креветками и томатами', "category": 'pasta', "variants": [('', 790)],
        "desc": '320 г',
        "comp": 'Спагетти, тигровые креветки, томаты черри, шпинат, пармезан, сливки, пикантный соус',
        "kbju": 'Порция 320 г: 637 ккал | Б: 25.3 | Ж: 43.5 | У: 33.3',
        "img": 'https://images.unsplash.com/photo-1563379926898-05f4575a45d8?w=400&q=80',
    },
    'p2': {
        "title": 'Паста с курицей и грибами', "category": 'pasta', "variants": [('', 650)],
        "desc": '290 г',
        "comp": 'Спагетти, куриное филе, шампиньоны, пармезан, сливки, чеснок, паприка',
        "kbju": 'Порция 290 г: 621 ккал | Б: 34.8 | Ж: 40 | У: 27.6',
        "img": 'https://images.unsplash.com/photo-1612874742237-6526221588e3?w=400&q=80',
    },
    'sa1': {
        "title": 'Зеленый салат со страчателлой', "category": 'salads', "variants": [('', 450)],
        "desc": '180 г',
        "comp": 'Авокадо хасс, огурец, страчателла, бобы эдамаме, смесь семян, лимонный сок, оливковое масло',
        "kbju": 'Порция 180 г: 358 ккал | Б: 8.1 | Ж: 32.4 | У: 10.3',
        "img": 'https://images.unsplash.com/photo-1512621776951-a57141f2eefd?w=400&q=80',
    },
    'sa2': {
        "title": 'Салат креветки с апельсинами', "category": 'salads', "variants": [('', 750)],
        "desc": '265 г',
        "comp": 'Тигровые креветки, апельсин, томаты черри, руккола, сливочное и оливковое масло, лимонный сок, соевый соус',
        "kbju": 'Порция 265 г: 374 ккал | Б: 11.9 | Ж: 30.5 | У: 11.9',
        "img": 'https://images.unsplash.com/photo-1540420773420-3366772f4999?w=400&q=80',
    },
    'sa3': {
        "title": 'Цезарь с креветками', "category": 'salads', "variants": [('', 650)],
        "desc": '185 г',
        "comp": 'Тигровые креветки, томаты черри, гренки, пармезан, соус цезарь (дижонская горчица, тунец, каперсы, чеснок, яйцо, лимонный сок)',
        "kbju": 'Порция 185 г: 542 ккал | Б: 17.8 | Ж: 46.4 | У: 12.2',
        "img": 'https://images.unsplash.com/photo-1550304943-4f24f54ddde9?w=400&q=80',
    },
    'sa4': {
        "title": 'Цезарь с курицей', "category": 'salads', "variants": [('', 570)],
        "desc": '165 г',
        "comp": 'Куриное филе, томаты черри, гренки, пармезан, соус цезарь (дижонская горчица, тунец, каперсы, чеснок, паприка, яйцо, лимонный сок)',
        "kbju": 'Порция 165 г: 457 ккал | Б: 15.2 | Ж: 38 | У: 12.2',
        "img": 'https://images.unsplash.com/photo-1550304943-4f24f54ddde9?w=400&q=80',
    },
}

# === КОНЕЦ КАТАЛОГА ===
def canonical_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

def sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()

def allowed_addons(pid):
    return CUSTOM_ADDONS_BY_PROD.get(pid, SWEET_ADDONS if MENU_CATALOG[pid]['category']=='sweet-bf' else {})

def public_catalog():
    products = []
    for pid, p in MENU_CATALOG.items():
        products.append(dict(id=pid, title=p['title'], category=p['category'], desc=p['desc'], comp=p['comp'],
            kbju=p['kbju'], img=p['img'], variants=[dict(size=s,price=v) for s,v in p['variants']],
            is_drink=p['category'] in DRINK_CATEGORIES, fast=pid in FAST_DRINK_IDS,
            milk=pid in HAS_ALT_MILK or pid in PORRIDGE_IDS, porridge=pid in PORRIDGE_IDS,
            syrup=pid in HAS_SYRUP_LIST, bumble=pid in HAS_BUMBLE_MODS,
            cinnamon=pid in HAS_CINNAMON, egg=pid in HAS_EGG_CHOICE,
            addons=[dict(name=n,price=v) for n,v in allowed_addons(pid).items()]))
    return dict(products=products, limits=LIMITS, schedule=SCHEDULE, prep=PREP,
                milk_list=MILK_LIST, syrups=SYRUPS_LIST, egg_choices=EGG_CHOICES,
                bumble_syrups=BUMBLE_SYRUPS, bumble_temps=BUMBLE_TEMPS,
                syrup_price=SYRUP_PRICE, porridge_milk_price=PORRIDGE_ALT_MILK_PRICE, alt_milk_prices=ALT_MILK_PRICES)

CATALOG = public_catalog()
# Include list order in the version; variant index is part of the persisted configuration.
CATALOG_VERSION = sha(canonical_json(CATALOG))

# === ЛОГИ, СОЕДИНЕНИЯ, МИГРАЦИИ ===
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('calido')
# Avoid third-party exception logging with URLs containing bot tokens.
logging.getLogger('TeleBot').setLevel(logging.CRITICAL)
logging.getLogger('urllib3').setLevel(logging.WARNING)
if not TOKEN:
    raise RuntimeError('BOT_TOKEN не задан')
bot = telebot.TeleBot(TOKEN, threaded=False)
apihelper.CONNECT_TIMEOUT = 3
apihelper.READ_TIMEOUT = 5
STARTED = time.time()
state_lock = threading.Lock()
state = {'poll':0., 'scheduler':0., 'outbox':0., 'reconcile':0., 'db':False, 'db_size':None, 'reconcile_ok':False, 'poll_leader':False, 'menu_sync_ok':None}
err_lock = threading.Lock()
errors = deque(maxlen=1000)
err_last_logged = {}

def heartbeat(name, value=None):
    with state_lock:
        state[name] = time.time() if value is None else value

def sqlite_error_reason(exc):
    # Fixed safe diagnostic tokens only; never emit raw exception messages, paths, or SQL.
    name = (getattr(exc, 'sqlite_errorname', '') or '').upper()
    msg = str(exc).lower()
    if 'FULL' in name or 'full' in msg:
        return 'disk_full'
    if 'READONLY' in name or 'readonly' in msg:
        return 'db_readonly'
    if 'BUSY' in name or 'busy' in msg:
        return 'db_busy'
    if 'LOCKED' in name or 'locked' in msg:
        return 'db_locked'
    if 'IOERR' in name or 'disk i/o' in msg or 'i/o error' in msg:
        return 'disk_io'
    if 'CANTOPEN' in name or 'unable to open' in msg:
        return 'cant_open'
    if 'CORRUPT' in name or 'NOTADB' in name or 'malformed' in msg or 'corrupt' in msg:
        return 'db_corrupt'
    if 'CONSTRAINT' in name or 'constraint' in msg or 'unique' in msg:
        return 'constraint'
    if 'SCHEMA' in name or 'no such table' in msg or 'no such column' in msg:
        return 'schema_err'
    return ''

def mark_disk_fault(reason='disk_full'):
    global _last_disk_fault_ts, _last_disk_fault_reason, _storage_recovery_streak
    with _disk_fault_lock:
        _last_disk_fault_ts = time.time()
        _last_disk_fault_reason = str(reason or 'disk_full')[:40]
        _storage_recovery_streak = 0
    DISK_FAULT.set()

def clear_disk_fault():
    global _storage_recovery_streak
    with _disk_fault_lock:
        DISK_FAULT.clear()
        _storage_recovery_streak = 0

def detect_disk_fault(exc):
    if isinstance(exc, sqlite3.OperationalError):
        reason = sqlite_error_reason(exc)
        if reason in ('disk_full', 'db_readonly'):
            mark_disk_fault(reason)
            return reason
    elif isinstance(exc, OSError):
        err_no = getattr(exc, 'errno', None)
        if err_no == errno.ENOSPC:
            mark_disk_fault('ENOSPC')
            return 'ENOSPC'
        if err_no == errno.EROFS:
            mark_disk_fault('EROFS')
            return 'EROFS'
    return ''

def report_error(area, exc=None):
    # Never print raw exception text, URLs, credentials, or customer data.
    typ = type(exc).__name__ if exc is not None else 'Error'
    # Only numeric status codes and fixed operation/reason tokens; never raw provider bodies or URLs.
    if isinstance(exc, HTTPError):
        code = exc.code
        if type(code) is int and 100 <= code <= 599:
            typ += f' HTTP {code}'
        operation = getattr(exc, 'calido_operation', None)
        if operation in ('payments_list', 'refunds_list', 'payment_lookup'):
            typ += ' ' + operation
    elif isinstance(exc, apihelper.ApiTelegramException):
        code = getattr(exc, 'error_code', None)
        if type(code) is int and 100 <= code <= 599:
            typ += f' HTTP {code}'
    elif isinstance(exc, sqlite3.Error):
        reason = sqlite_error_reason(exc)
        if reason:
            typ += ' ' + reason
    elif isinstance(exc, OSError):
        err_no = getattr(exc, 'errno', None)
        code_name = errno.errorcode.get(err_no) if type(err_no) is int else None
        if code_name:
            typ += ' ' + code_name
    detect_disk_fault(exc)
    now = time.time()
    area_s = area[:80]
    typ_s = typ[:80]
    key = (area_s, typ_s)
    should_record = False
    with err_lock:
        last_ts = err_last_logged.get(key, 0.)
        if now - last_ts >= ERROR_DEDUP_SEC:
            err_last_logged[key] = now
            if len(err_last_logged) > 500:
                cutoff = now - ERROR_DEDUP_SEC * 2
                for k in [k for k, v in err_last_logged.items() if v < cutoff]:
                    err_last_logged.pop(k, None)
            errors.append((now, area_s, typ_s))
            should_record = True
    if should_record:
        log.warning('%s: %s', area_s, typ_s)

class Busy(Exception): pass
class BadRequest(Exception): pass
class Conflict(Exception): pass
class AuthError(Exception):
    def __init__(self, message, reason='unspecified'):
        super().__init__(message)
        self.reason = reason

_JSON_COLS = {'items_json', 'user_json'}
_BOOL_COLS = {'is_delayed', 'has_food', 'test_order', 'refund_hold', 'revoked', 'ready_button', 'terminal', 'alert_sent', 'active', 'test', 'accepted'}

class _JsonParam:
    __slots__ = ('value',)
    def __init__(self, value):
        self.value = value

def Json(value):
    return _JsonParam(value)

def _adapt_param(v):
    if isinstance(v, _JsonParam):
        return json.dumps(v.value, ensure_ascii=False)
    if isinstance(v, bool):
        return 1 if v else 0
    return v

def _dict_factory(cursor, row):
    d = {}
    for idx, col in enumerate(cursor.description):
        name = col[0]
        val = row[idx]
        if val is not None:
            if name in _JSON_COLS and isinstance(val, str):
                val = json.loads(val)
            elif name in _BOOL_COLS and isinstance(val, int):
                val = bool(val)
        d[name] = val
    return d

class SQLiteCursor:
    def __init__(self, raw_cur):
        self._cur = raw_cur
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
    def execute(self, sql, params=None):
        if params is None:
            self._cur.execute(sql)
        else:
            self._cur.execute(sql, tuple(_adapt_param(x) for x in params))
        return self
    def executemany(self, sql, seq):
        self._cur.executemany(sql, [tuple(_adapt_param(x) for x in row) for row in seq])
        return self
    def executescript(self, script):
        self._cur.executescript(script)
        return self
    def fetchone(self):
        return self._cur.fetchone()
    def fetchall(self):
        return self._cur.fetchall()
    @property
    def rowcount(self):
        return self._cur.rowcount
    @property
    def lastrowid(self):
        return self._cur.lastrowid
    def close(self):
        try:
            self._cur.close()
        except Exception:
            pass

class SQLiteConn:
    def __init__(self, raw):
        self._raw = raw
    def cursor(self):
        return SQLiteCursor(self._raw.cursor())
    def execute(self, sql, params=None):
        return self._raw.execute(sql, () if params is None else tuple(_adapt_param(x) for x in params))
    def commit(self):
        if self._raw.in_transaction:
            self._raw.execute('COMMIT')
    def rollback(self):
        if self._raw.in_transaction:
            self._raw.execute('ROLLBACK')
    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass

_db_conn_raw = None
_db_lock = threading.Lock()
_ro_local = threading.local()
http_db_slots = threading.BoundedSemaphore(12)
invoice_slots = threading.BoundedSemaphore(8)

def _secure_db_perms():
    for suffix in ('', '-wal', '-shm'):
        path = DB_PATH + suffix
        if os.path.exists(path):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

def _open_sqlite():
    global _db_conn_raw
    if _db_conn_raw is not None:
        return _db_conn_raw
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    if parent:
        os.makedirs(parent, exist_ok=True)
    raw = sqlite3.connect(DB_PATH, timeout=DB_CONNECT_TIMEOUT, isolation_level=None, check_same_thread=False)
    raw.row_factory = _dict_factory
    raw.execute('PRAGMA journal_mode=WAL')
    raw.execute('PRAGMA synchronous=FULL')
    raw.execute('PRAGMA busy_timeout=5000')
    raw.execute('PRAGMA temp_store=MEMORY')
    raw.execute('PRAGMA foreign_keys=ON')
    _secure_db_perms()
    _db_conn_raw = raw
    return raw

def _close_sqlite():
    global _db_conn_raw
    if _db_conn_raw is not None:
        try:
            _db_conn_raw.close()
        except Exception:
            pass
        _db_conn_raw = None

def _open_sqlite_ro():
    raw = getattr(_ro_local, 'conn', None)
    if raw is not None and getattr(_ro_local, 'path', None) == DB_PATH:
        return raw
    _close_sqlite_ro()
    raw = sqlite3.connect(DB_PATH, timeout=DB_CONNECT_TIMEOUT, isolation_level=None, check_same_thread=False)
    raw.row_factory = _dict_factory
    raw.execute('PRAGMA query_only=ON')
    raw.execute('PRAGMA busy_timeout=5000')
    raw.execute('PRAGMA temp_store=MEMORY')
    _ro_local.conn = raw
    _ro_local.path = DB_PATH
    return raw

def _close_sqlite_ro():
    raw = getattr(_ro_local, 'conn', None)
    if raw is not None:
        try:
            raw.close()
        except Exception:
            pass
    _ro_local.conn = None
    _ro_local.path = None

def db_file_size():
    total = 0
    for suffix in ('', '-wal', '-shm'):
        try:
            total += os.path.getsize(DB_PATH + suffix)
        except OSError:
            pass
    return total

@contextmanager
def db_conn(http=False, migration=False, readonly=False):
    if readonly:
        reserved = False
        conn = None
        try:
            if http:
                reserved = http_db_slots.acquire(timeout=DB_WAIT)
                if not reserved:
                    raise Busy('Сервер занят. Повторите попытку.')
            for attempt in range(2):
                try:
                    raw = _open_sqlite_ro()
                    if raw.in_transaction:
                        raw.execute('ROLLBACK')
                    raw.execute('BEGIN DEFERRED')
                    conn = SQLiteConn(raw)
                    break
                except (sqlite3.Error, OSError):
                    _close_sqlite_ro()
                    conn = None
                    if attempt:
                        raise
            yield conn
            conn.rollback()
        except BaseException as e:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    _close_sqlite_ro()
                if isinstance(e, (sqlite3.DatabaseError, OSError)):
                    _close_sqlite_ro()
            raise
        finally:
            if reserved:
                http_db_slots.release()
        return

    previous_wake = getattr(TX_EVENTS, 'queued', False)
    previous_ops = getattr(TX_EVENTS, 'invalidate_ops', False)
    TX_EVENTS.queued = False
    TX_EVENTS.invalidate_ops = False
    reserved = False
    acquired = False
    conn = None
    broken = False
    try:
        if http:
            reserved = http_db_slots.acquire(timeout=DB_WAIT)
            if not reserved:
                raise Busy('Сервер занят. Повторите попытку.')
        acquired = _db_lock.acquire(timeout=DB_WAIT * (10 if migration else 1))
        if not acquired:
            raise Busy('База данных занята.')
        for attempt in range(2):
            try:
                raw = _open_sqlite()
                if raw.in_transaction:
                    raw.execute('ROLLBACK')
                raw.execute('BEGIN IMMEDIATE')
                conn = SQLiteConn(raw)
                break
            except (sqlite3.Error, OSError):
                _close_sqlite()
                conn = None
                if attempt:
                    raise
        yield conn
        conn.commit()
        if TX_EVENTS.invalidate_ops:
            invalidate_ops_cache()
        if TX_EVENTS.queued:
            OUTBOX_WAKE.set()
            SCHEDULER_WAKE.set()
    except BaseException as e:
        detect_disk_fault(e)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                broken = True
            broken = broken or isinstance(e, (sqlite3.DatabaseError, OSError))
            if broken:
                _close_sqlite()
        raise
    finally:
        if acquired:
            _db_lock.release()
        if reserved:
            http_db_slots.release()
        TX_EVENTS.queued = previous_wake
        TX_EVENTS.invalidate_ops = previous_ops

def next_order_no(cur):
    cur.execute("SELECT value FROM calido_meta WHERE key='order_no_seq'")
    row = cur.fetchone()
    if row:
        val = int(row['value']) + 1
    else:
        cur.execute('SELECT COALESCE(MAX(order_no), 0) AS n FROM orders')
        val = int(cur.fetchone()['n']) + 1
    meta_write(cur, 'order_no_seq', val)
    return val

def init_db():
    with db_conn(migration=True) as conn, conn.cursor() as cur:
        cur.execute('''CREATE TABLE IF NOT EXISTS orders (
            order_key TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            text TEXT NOT NULL, structured_receipt TEXT, ready_label TEXT, target_hhmm TEXT,
            prep_minutes INTEGER NOT NULL DEFAULT 10, is_delayed INTEGER NOT NULL DEFAULT 0,
            has_food INTEGER NOT NULL DEFAULT 0, total_sum INTEGER NOT NULL, short_items TEXT,
            prod_ids TEXT, payment_charge_id TEXT, paid_time TEXT, paid_at REAL,
            ready_at REAL, remind_at REAL, created_at REAL NOT NULL,
            order_no INTEGER, operation_id TEXT, request_hash TEXT, catalog_version TEXT,
            items_json TEXT, currency TEXT NOT NULL DEFAULT 'RUB', target_at REAL,
            target_mode TEXT NOT NULL DEFAULT 'fixed', invoice_link TEXT, invoice_lease REAL,
            invoice_claim TEXT, processing_at REAL, precheckout_id TEXT,
            provider_charge_id TEXT, issue TEXT, updated_at REAL,
            customer_received_at REAL, test_order INTEGER NOT NULL DEFAULT 0, staff_chat_id INTEGER,
            refund_minor INTEGER NOT NULL DEFAULT 0, refund_hold INTEGER NOT NULL DEFAULT 0, refund_decision TEXT,
            CHECK (total_sum>=0 AND prep_minutes>=0))''')
        cur.execute('PRAGMA table_info(orders)')
        existing_cols = {r['name'] for r in cur.fetchall()}
        for col, definition in {
            'structured_receipt':'TEXT','prod_ids':'TEXT','payment_charge_id':'TEXT',
            'order_no':'INTEGER','operation_id':'TEXT','request_hash':'TEXT','catalog_version':'TEXT',
            'items_json':'TEXT','currency':"TEXT NOT NULL DEFAULT 'RUB'", 'target_at':'REAL',
            'target_mode':"TEXT NOT NULL DEFAULT 'fixed'",'invoice_link':'TEXT','invoice_lease':'REAL',
            'invoice_claim':'TEXT','processing_at':'REAL','precheckout_id':'TEXT',
            'provider_charge_id':'TEXT','issue':'TEXT','updated_at':'REAL',
            'customer_received_at':'REAL','test_order':'INTEGER NOT NULL DEFAULT 0','staff_chat_id':'INTEGER',
            'refund_minor':'INTEGER NOT NULL DEFAULT 0','refund_hold':'INTEGER NOT NULL DEFAULT 0','refund_decision':'TEXT',
        }.items():
            if col not in existing_cols:
                cur.execute(f'ALTER TABLE orders ADD COLUMN {col} {definition}')
        for stmt in (
            'CREATE TABLE IF NOT EXISTS stop_list (prod_id TEXT PRIMARY KEY)',
            'CREATE TABLE IF NOT EXISTS calido_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)',
            '''CREATE TABLE IF NOT EXISTS payments (
              id INTEGER PRIMARY KEY AUTOINCREMENT, order_key TEXT, chat_id INTEGER,
              telegram_charge_id TEXT, provider_charge_id TEXT,
              amount_minor INTEGER NOT NULL, currency TEXT NOT NULL, paid_at REAL NOT NULL,
              source TEXT NOT NULL, status TEXT NOT NULL, issue TEXT,
              provider_status TEXT, refunded_minor INTEGER NOT NULL DEFAULT 0,
              checked_at REAL, resolved_at REAL)''',
            '''CREATE TABLE IF NOT EXISTS payment_refunds (
              refund_id TEXT PRIMARY KEY, provider_charge_id TEXT NOT NULL,
              amount_minor INTEGER NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL,
              created_at REAL NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS order_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT, order_key TEXT NOT NULL, old_status TEXT, new_status TEXT NOT NULL,
              actor_id INTEGER, reason TEXT, created_at REAL NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS admin_audit (
              id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER NOT NULL, action TEXT NOT NULL,
              subject TEXT, created_at REAL NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS sessions (
              token_hash TEXT PRIMARY KEY, init_hash TEXT UNIQUE NOT NULL, chat_id INTEGER NOT NULL,
              user_json TEXT NOT NULL, created_at REAL NOT NULL, last_seen REAL NOT NULL,
              expires_at REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)''',
            '''CREATE TABLE IF NOT EXISTS notification_outbox (
              id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT NOT NULL UNIQUE, order_key TEXT,
              group_key TEXT NOT NULL, part INTEGER NOT NULL, chat_id INTEGER NOT NULL,
              kind TEXT NOT NULL, body TEXT NOT NULL, ready_button INTEGER NOT NULL DEFAULT 0,
              created_at REAL NOT NULL, available_at REAL NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0, lease_until REAL, lease_token TEXT,
              delivered_at REAL, telegram_message_id INTEGER, terminal INTEGER NOT NULL DEFAULT 0,
              alert_sent INTEGER NOT NULL DEFAULT 0, last_error TEXT)''',
            '''CREATE TABLE IF NOT EXISTS technical_errors (
              id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, area TEXT NOT NULL, kind TEXT NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS monitor_alerts (
              key TEXT PRIMARY KEY, active INTEGER NOT NULL, last_alert REAL NOT NULL)''',
            'CREATE UNIQUE INDEX IF NOT EXISTS calido_order_no_uq ON orders(order_no)',
            'CREATE UNIQUE INDEX IF NOT EXISTS calido_order_op_uq ON orders(chat_id, operation_id) WHERE operation_id IS NOT NULL',
            'CREATE INDEX IF NOT EXISTS idx_orders_chat_status ON orders(chat_id,status)',
            'CREATE INDEX IF NOT EXISTS idx_orders_remind ON orders(status,remind_at)',
            'CREATE INDEX IF NOT EXISTS idx_orders_pending_cleanup ON orders(status,created_at)',
            'CREATE INDEX IF NOT EXISTS calido_orders_paid_idx ON orders(chat_id,paid_at DESC)',
            "CREATE INDEX IF NOT EXISTS calido_orders_processing_idx ON orders(processing_at) WHERE status='payment_processing'",
            'CREATE UNIQUE INDEX IF NOT EXISTS calido_pay_tg_uq ON payments(telegram_charge_id) WHERE telegram_charge_id IS NOT NULL',
            'CREATE UNIQUE INDEX IF NOT EXISTS calido_pay_yk_uq ON payments(provider_charge_id) WHERE provider_charge_id IS NOT NULL',
            'CREATE INDEX IF NOT EXISTS calido_pay_order_idx ON payments(order_key)',
            'CREATE INDEX IF NOT EXISTS calido_pay_time_idx ON payments(paid_at DESC)',
            'CREATE INDEX IF NOT EXISTS calido_pay_issues_idx ON payments(status,paid_at DESC)',
            'CREATE INDEX IF NOT EXISTS calido_outbox_due_idx ON notification_outbox(available_at,id) WHERE delivered_at IS NULL AND terminal=0',
            'CREATE INDEX IF NOT EXISTS calido_outbox_group_idx ON notification_outbox(group_key,part)',
            'CREATE INDEX IF NOT EXISTS calido_sessions_exp_idx ON sessions(expires_at)',
            'CREATE INDEX IF NOT EXISTS calido_sessions_user_idx ON sessions(chat_id)',
            'CREATE INDEX IF NOT EXISTS calido_events_order_idx ON order_events(order_key,created_at)',
        ):
            cur.execute(stmt)
        cur.execute("SELECT value FROM calido_meta WHERE key='v2_migrated'")
        if not cur.fetchone():
            now=time.time()
            cur.execute("UPDATE orders SET status='payment_review', issue='legacy_unverified', updated_at=? WHERE status IN ('pending','expired')", (now,))
            cur.execute('''INSERT INTO payments(order_key,chat_id,telegram_charge_id,amount_minor,currency,paid_at,source,status)
                SELECT order_key,chat_id,payment_charge_id,CAST(total_sum AS INTEGER)*100,'RUB',paid_at,'legacy','accepted'
                FROM orders WHERE paid_at IS NOT NULL AND COALESCE(payment_charge_id,'')<>''
                ON CONFLICT DO NOTHING''')
            cur.execute("INSERT INTO calido_meta(key,value) VALUES ('v2_migrated',?),('reconcile_from',?),('refund_from',?)", (str(now),str(now-3600),str(now-3600)))
    _secure_db_perms()
    heartbeat('db', True)

def order_event(cur, key, old, new, actor=None, reason=None):
    cur.execute('INSERT INTO order_events(order_key,old_status,new_status,actor_id,reason,created_at) VALUES (?,?,?,?,?,?)',
                (key,old,new,actor,reason,time.time()))

def audit(cur, actor, action, subject=''):
    cur.execute('INSERT INTO admin_audit(actor_id,action,subject,created_at) VALUES (?,?,?,?)', (actor,action,str(subject)[:180],time.time()))

# === АВТОРИЗАЦИЯ И RATE LIMIT ===
rate_lock=threading.Lock()
rate_buckets=OrderedDict()
RATE_MAX_KEYS=12000

def take_rate(key, limit, period=60):
    t=time.monotonic()
    with rate_lock:
        old=rate_buckets.get(key)
        tokens,last=old if old else (float(limit),t)
        tokens=min(float(limit),tokens+(t-last)*limit/period)
        ok=tokens>=1
        rate_buckets[key]=(tokens-1 if ok else tokens,t)
        rate_buckets.move_to_end(key)
        while rate_buckets and (len(rate_buckets)>RATE_MAX_KEYS or t-next(iter(rate_buckets.values()))[1]>900):
            rate_buckets.popitem(last=False)
        return ok

_PROXY_NETS = tuple(ipaddress.ip_network(cidr) for cidr in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8', '100.64.0.0/10', '::1/128', 'fc00::/7'
))

def _parse_ip(value):
    try:
        return ipaddress.ip_address((value or '').strip())
    except ValueError:
        return None

def _is_proxy_ip(ip_obj):
    return any(ip_obj in net for net in _PROXY_NETS)

def client_ip():
    remote_raw = request.remote_addr or ''
    remote_ip = _parse_ip(remote_raw)
    # Only trust forwarding headers if the direct peer is an internal/loopback reverse proxy.
    if TRUST_PROXY and remote_ip is not None and _is_proxy_ip(remote_ip):
        x_real = _parse_ip(request.headers.get('X-Real-IP', ''))
        if x_real is not None and not _is_proxy_ip(x_real):
            return str(x_real)
        xff = request.headers.get('X-Forwarded-For', '')
        if xff:
            parts = [p.strip() for p in xff.split(',') if p.strip()]
            # Pick rightmost non-proxy IP (appended by edge proxy; immune to spoofed leftmost header).
            for part in reversed(parts[-8:]):
                parsed = _parse_ip(part)
                if parsed is not None and not _is_proxy_ip(parsed):
                    return str(parsed)
        if x_real is not None:
            return str(x_real)
    return str(remote_ip) if remote_ip is not None else (remote_raw or 'unknown')

def verify_init_data(value):
    if not isinstance(value,str) or not value:
        raise AuthError('Откройте меню заново через Telegram.','init_missing')
    if len(value)>12000:
        raise AuthError('Недействительная авторизация. Откройте меню заново.','init_too_long')
    reason='init_malformed'
    try:
        pairs=parse_qsl(value,keep_blank_values=True,strict_parsing=True,max_num_fields=40)
        if len(pairs)!=len(dict(pairs)): raise ValueError()
        parsed=dict(pairs); received=parsed.pop('hash')
        auth_date=int(parsed['auth_date']); now=time.time()
        if not re.fullmatch(r'[0-9a-f]{64}',received): raise ValueError()
        if now-auth_date>AUTH_MAX_AGE:
            reason='init_too_old'; raise ValueError()
        if auth_date-now>30:
            reason='init_in_future'; raise ValueError()
        check='\n'.join(f'{k}={v}' for k,v in sorted(parsed.items()))
        key=hmac.new(b'WebAppData',TOKEN.encode(),hashlib.sha256).digest()
        if not hmac.compare_digest(received,hmac.new(key,check.encode(),hashlib.sha256).hexdigest()):
            reason='init_bad_signature'; raise ValueError()
        reason='init_bad_user'
        user=json.loads(parsed['user']); uid=user['id']
        if type(uid) is not int or not 0<uid<2**63: raise ValueError()
        safe={'id':uid,'first_name':str(user.get('first_name') or 'Гость')[:80], 'username':str(user.get('username') or '')[:64]}
        return safe, received
    except (ValueError,TypeError,KeyError,OverflowError,AttributeError):
        raise AuthError('Недействительная авторизация. Откройте меню заново.',reason) from None

def _touch_session_async(th, now):
    try:
        with db_conn(http=True) as conn, conn.cursor() as cur:
            cur.execute('UPDATE sessions SET last_seen=? WHERE token_hash=? AND revoked=0 AND last_seen<?', (now, th, now))
    except Exception:
        pass

def session_user(cur=None, readonly=True):
    raw=request.headers.get('X-Calido-Session','')
    if not raw: raise AuthError('Сессия истекла. Откройте меню заново.','session_header_missing')
    if not re.fullmatch(r'[A-Za-z0-9_-]{40,100}',raw):
        raise AuthError('Сессия истекла. Откройте меню заново.','session_token_format')
    if not take_rate(('session_ip',client_ip()),600): raise Busy('Слишком много запросов.')
    now=time.time(); th=sha(raw)
    if cur is not None:
        user_obj, needs_touch = session_user_from_db(cur, th, now, readonly=readonly)
        return user_obj, (th if needs_touch else None)
    with db_conn(http=True, readonly=True) as conn, conn.cursor() as c:
        user_obj, needs_touch = session_user_from_db(c, th, now, readonly=True)
    if needs_touch:
        _touch_session_async(th, now)
    return user_obj

def session_user_from_db(cur, th, now, readonly=True):
    cur.execute('SELECT * FROM sessions WHERE token_hash=?',(th,))
    row=cur.fetchone()
    reason=None
    if not row: reason='session_unknown'
    elif row['revoked']: reason='session_revoked'
    elif row['expires_at']<=now: reason='session_max_age'
    elif row['last_seen']<=now-SESSION_IDLE: reason='session_idle'
    if reason: raise AuthError('Сессия истекла. Откройте меню заново.',reason)
    needs_touch = (now - row['last_seen'] >= 120)
    if needs_touch and not readonly:
        cur.execute('UPDATE sessions SET last_seen=? WHERE token_hash=? AND revoked=0',(now,th))
        needs_touch = False
    return row['user_json'], needs_touch

# === СТОП-ЛИСТ ===
stop_lock=threading.Lock()
stop_cache=None
stop_ts=0.
stop_generation=0

def invalidate_stoplist():
    global stop_ts,stop_generation
    with stop_lock:
        stop_ts=0.; stop_generation+=1

def strict_stoplist(cur, lock=False):
    # Serialized by the SQLite transaction lock.
    cur.execute('SELECT prod_id FROM stop_list')
    return {r['prod_id'] for r in cur.fetchall()}

def cached_stoplist():
    global stop_cache,stop_ts
    with stop_lock:
        if stop_cache is not None and time.monotonic()-stop_ts<STOPLIST_CACHE_TTL: return set(stop_cache)
        generation=stop_generation
    with db_conn(http=True, readonly=True) as conn, conn.cursor() as cur:
        fresh=strict_stoplist(cur)
    with stop_lock:
        if generation==stop_generation:
            stop_cache=set(fresh); stop_ts=time.monotonic()
    return fresh

# === СЕРВЕРНЫЙ РАСЧЁТ ===
def saratov_now(ts=None):
    return datetime.now(SARATOV_TZ) if ts is None else datetime.fromtimestamp(ts,SARATOV_TZ)

def hhmm(minutes): return f'{minutes//60:02d}:{minutes%60:02d}'

def schedule_rules(dt):
    return dict(SCHEDULE['weekend' if dt.weekday()>=5 else 'weekday'],now_min=dt.hour*60+dt.minute)

def prep_minutes(fast,regular,food):
    def duration(k,n):
        if not n: return 0
        return next((m for top,m in PREP[k] if n<=top),PREP[k][-1][1])
    return max(5,duration('fast',fast),duration('regular',regular),duration('food',food))

def validate_schedule(target,mode,minutes,food,now):
    r=schedule_rules(now); n=r['now_min']
    start=max(r['drinks_open'],r['kitchen_open']) if food else r['drinks_open']
    close=r['kitchen_close'] if food else r['drinks_close']
    if n>=r['drinks_close']: raise BadRequest(f'Кофейня закрыта (до {hhmm(r["drinks_close"])}).')
    if food and n>=close: raise BadRequest(f'Кухня работает до {hhmm(close)}.')
    earliest=max(n,start)+minutes
    if earliest>close: raise BadRequest(f'До закрытия ({hhmm(close)}) не успеем приготовить заказ.')
    if mode=='asap': t=earliest
    else:
        if not isinstance(target,str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',target): raise BadRequest('Выберите корректное время готовности.')
        h,m=map(int,target.split(':')); t=h*60+m
        if t<earliest or t>close: raise BadRequest('Выбранное время уже недоступно. Обновите время заказа.')
    text=hhmm(t)
    delayed=(t-n)>25 or n<start
    label=f'К открытию ({text})' if n<start and t==earliest else (f'Как можно скорее (к {text})' if mode=='asap' or t==earliest else f'К {text}')
    dt=now.replace(hour=t//60,minute=t%60,second=0,microsecond=0)
    return text,dt.timestamp(),delayed,label

def enum_value(cfg,key,values,default,enabled=True):
    raw=cfg.get(key,default)
    if not enabled:
        if raw not in (default,'',None): raise BadRequest('Модификатор недоступен для этой позиции.')
        return default
    if not isinstance(raw,str) or raw not in values: raise BadRequest('Некорректный модификатор.')
    return raw

def calculate_item(cfg):
    if not isinstance(cfg,dict): raise BadRequest('Некорректная конфигурация товара.')
    pid=cfg.get('prodId')
    if not isinstance(pid,str) or pid not in MENU_CATALOG: raise BadRequest('Неизвестный товар.')
    p=MENU_CATALOG[pid]; idx=cfg.get('varIdx',0)
    if type(idx) is not int or not 0<=idx<len(p['variants']): raise BadRequest('Некорректный объём.')
    size,price=p['variants'][idx]; mods=[size] if size else []
    drink=p['category'] in DRINK_CATEGORIES
    milk=enum_value(cfg,'milk',MILK_LIST,'Обычное',pid in HAS_ALT_MILK or pid in PORRIDGE_IDS)
    syrup=enum_value(cfg,'syrup',SYRUPS_LIST,'Без сиропа',pid in HAS_SYRUP_LIST)
    bs=enum_value(cfg,'bumbleSyrup',BUMBLE_SYRUPS,'С сиропом',pid in HAS_BUMBLE_MODS)
    temp=enum_value(cfg,'temp',BUMBLE_TEMPS,'Со льдом',pid in HAS_BUMBLE_MODS)
    egg=enum_value(cfg,'eggType',EGG_CHOICES,'Глазунья' if pid in HAS_EGG_CHOICE else '',pid in HAS_EGG_CHOICE)
    cin=cfg.get('cinnamon',False); sugar=cfg.get('sugar',0)
    if type(cin) is not bool or (cin and pid not in HAS_CINNAMON): raise BadRequest('Некорректная добавка корицы.')
    if type(sugar) is not int or not 0<=sugar<=3 or (sugar and not drink): raise BadRequest('Некорректное количество сахара.')
    raw_add=cfg.get('addons',[]); allowed=allowed_addons(pid)
    if not isinstance(raw_add,list) or len(raw_add)>len(allowed) or any(not isinstance(a,str) or a not in allowed for a in raw_add) or len(set(raw_add))!=len(raw_add): raise BadRequest('Недоступная добавка к товару.')
    addons=[a for a in allowed if a in raw_add]
    if milk!='Обычное':
        price+=PORRIDGE_ALT_MILK_PRICE if pid in PORRIDGE_IDS else ALT_MILK_PRICES.get(size,0); mods.append('молоко: '+milk.lower())
    if syrup!='Без сиропа': price+=SYRUP_PRICE; mods.append('сироп: '+syrup.lower())
    if pid in HAS_BUMBLE_MODS: mods.extend((bs.lower(),temp.lower()))
    if cin: mods.append('+корица')
    if sugar: mods.append(f'сахар: {sugar}')
    if pid in HAS_EGG_CHOICE: mods.append(egg.lower())
    for a in addons: price+=allowed[a]; mods.append('+'+a.lower())
    config=dict(prodId=pid,varIdx=idx,milk=milk,syrup=syrup,bumbleSyrup=bs,temp=temp,cinnamon=cin,sugar=sugar,eggType=egg,addons=addons)
    return dict(prod_id=pid,title=p['title']+(' ('+', '.join(mods)+')' if mods else ''),price=price,is_drink=drink,config=config)

def normalize_items(raw):
    if not isinstance(raw,(list,dict)) or not raw or len(raw)>100: raise BadRequest('Корзина пуста или содержит слишком много позиций.')
    merged={}
    for item in (raw.values() if isinstance(raw,dict) else raw):
        if not isinstance(item,dict) or type(item.get('count')) is not int or not 1<=item['count']<=MAX_ITEM_QUANTITY: raise BadRequest('Некорректное количество товара.')
        built=calculate_item(item.get('config')); key=canonical_json(built['config'])
        if key not in merged: merged[key]=dict(built,count=0)
        merged[key]['count']+=item['count']
        if merged[key]['count']>MAX_ITEM_QUANTITY: raise BadRequest(f'Максимум {MAX_ITEM_QUANTITY} единиц одной позиции.')
    items=list(merged.values())
    if len(items)>MAX_CART_POSITIONS: raise BadRequest('Превышен лимит позиций.')
    drinks=sum(i['count'] for i in items if i['is_drink']); food=sum(i['count'] for i in items if not i['is_drink'])
    total=sum(i['price']*i['count'] for i in items)
    if drinks>MAX_DRINKS_QUANTITY or food>MAX_FOOD_QUANTITY or drinks+food>MAX_TOTAL_QUANTITY or total>MAX_ORDER_SUM: raise BadRequest('Слишком большой заказ. Обратитесь к сотрудникам кофейни.')
    fast=sum(i['count'] for i in items if i['prod_id'] in FAST_DRINK_IDS)
    return items,total,prep_minutes(fast,drinks-fast,food),bool(food)

def receipt_text(items,ready,total):
    lines=[]
    for drink,heading in ((True,'☕️ НАПИТКИ:'),(False,'🍽 ЕДА И ЗАВТРАКИ:')):
        group=[i for i in items if i['is_drink']==drink]
        if group:
            lines.append(heading)
            for i in group: lines.append(f"▫️ {i['title']}\n   Количество: {i['count']} шт. | Сумма: {i['price']*i['count']} ₽")
    lines.extend((f'⏰ Время готовности: {ready}',f'💰 Итого: {total} ₽','💳 Способ оплаты: Картой онлайн'))
    return '\n\n'.join(lines)

def legacy_plain(value):
    return html.unescape(re.sub(r'</?(?:b|i|code|strong|em)>','',value or ''))

def order_text(order, structured=False):
    value=order.get('structured_receipt' if structured else 'text') or ''
    return value if order.get('items_json') is not None else legacy_plain(value)

def user_label(user):
    return f"👤 Клиент: {user.get('first_name','Гость')} ({'@'+user['username'] if user.get('username') else 'без юзернейма'})\n\n"

# === ПОСТОЯННАЯ ОЧЕРЕДЬ УВЕДОМЛЕНИЙ ===
def orders_chat(): return BARISTA_CHAT_ID or ADMIN_ID

def split_message(text, limit=3200):
    # Telegram text limit is 4096; conservative UTF-16 budget accommodates emoji and headings.
    parts=[]; chunk=''; length=0
    for ch in str(text):
        units=2 if ord(ch)>0xFFFF else 1
        if length+units>limit:
            parts.append(chunk); chunk=''; length=0
        chunk+=ch; length+=units
    if chunk or not parts: parts.append(chunk or '—')
    return parts

def enqueue(cur, group, chat, kind, text, order_key=None, ready=False, when=None):
    if not chat: return
    now=time.time(); parts=split_message(text)
    for n,body in enumerate(parts,1):
        if len(parts)>1:
            number=re.search(r'Заказ №(\d+)',text)
            label='Заказ №'+number.group(1) if number else ('Заказ '+order_key if order_key else 'Calido Coffee')
            body=f'{label} • Часть {n}/{len(parts)}\n'+body
        cur.execute('''INSERT INTO notification_outbox(event_key,order_key,group_key,part,chat_id,kind,body,ready_button,created_at,available_at)
            VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_key) DO NOTHING''',
            (f'{group}:{n}',order_key,group,n,chat,kind,body,ready and n==len(parts),now,now if when is None else when))
        if cur.rowcount: TX_EVENTS.queued = True

def admin_notice(cur, group, text, order_key=None): enqueue(cur,group,ADMIN_ID,'admin',text,order_key)

def ready_markup(key):
    m=InlineKeyboardMarkup(); m.add(InlineKeyboardButton('✅ Готово (позвать гостя)',callback_data='ready_'+key)); return m

def notification_retry(attempt): return [5,15,30,60][min(max(attempt-1,0),3)]

def claim_notification():
    token=uuid.uuid4().hex; now=time.time()
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute('''SELECT n.id FROM notification_outbox n
            WHERE n.delivered_at IS NULL AND n.terminal=0 AND n.available_at<=?
              AND (n.lease_until IS NULL OR n.lease_until<?)
              AND NOT EXISTS (SELECT 1 FROM notification_outbox p WHERE p.group_key=n.group_key AND p.part<n.part AND p.delivered_at IS NULL AND p.terminal=0)
            ORDER BY CASE n.kind WHEN 'barista' THEN 0 WHEN 'reminder' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END,n.available_at,n.id
            LIMIT 1''',(now,now))
        picked=cur.fetchone()
        if not picked:
            return None
        cur.execute('''UPDATE notification_outbox SET lease_until=?,lease_token=?,attempts=attempts+1
            WHERE id=?''',(now+45,token,picked['id']))
        cur.execute('SELECT * FROM notification_outbox WHERE id=?',(picked['id'],))
        return cur.fetchone()

def telegram_error_info(exc):
    data=getattr(exc,'result_json',{}) or {}; code=getattr(exc,'error_code',None)
    if not isinstance(data,dict): data={}
    p=data.get('parameters') or {}
    retry=p.get('retry_after',0) if isinstance(p,dict) else 0
    return code, max(0,int(retry)) if isinstance(retry,(int,float)) else 0

def deliver_notification(row):
    try:
        # No network request is performed while a PostgreSQL transaction is open.
        key=row.get('order_key'); group=row['group_key']; late=group.startswith('late:')
        if key and (late or group in ('paid:'+key,'preorder:'+key,'reminder:'+key)):
            with db_conn() as conn,conn.cursor() as cur:
                cur.execute('SELECT status,customer_received_at,refund_hold,refund_decision FROM orders WHERE order_key=?',(key,)); state=cur.fetchone()
                if state and (state['refund_hold'] or state['refund_decision']=='cancel' or (late and (state['status']=='ready' or state['customer_received_at'] is not None))):
                    cur.execute('UPDATE notification_outbox SET terminal=1,lease_token=NULL,lease_until=NULL WHERE id=? AND lease_token=?',(row['id'],row['lease_token'])); return
        button=ready_markup(row['order_key']) if row['ready_button'] else None
        msg=bot.send_message(row['chat_id'],row['body'],reply_markup=button)
    except Exception as exc:
        code,retry=telegram_error_info(exc); delay=max(notification_retry(row['attempts']),retry)
        # A customer who blocked the bot must not clog the queue forever.
        terminal=code==403 and row['kind']=='client'
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute('''UPDATE notification_outbox SET lease_until=NULL,lease_token=NULL,available_at=?,last_error=?,terminal=?
                WHERE id=? AND lease_token=? AND delivered_at IS NULL''', (time.time()+delay,type(exc).__name__,terminal,row['id'],row['lease_token']))
        report_error('notification_'+row['kind'],exc)
        return
    # If the process crashes here, a retry can duplicate the message. Stable event/order IDs minimize ambiguity.
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute('''UPDATE notification_outbox SET delivered_at=?,telegram_message_id=?,lease_until=NULL,lease_token=NULL,last_error=NULL
            WHERE id=? AND lease_token=? AND delivered_at IS NULL RETURNING alert_sent''',(time.time(),msg.message_id,row['id'],row['lease_token']))
        changed=cur.fetchone()
        if changed and changed['alert_sent'] and row['kind'] in ('barista','reminder'):
            cur.execute("SELECT 1 FROM notification_outbox WHERE group_key=? AND delivered_at IS NULL AND terminal=0 LIMIT 1",(row['group_key'],))
            if not cur.fetchone(): admin_notice(cur,'delivery-restored:'+row['group_key'],f"✅ Доставка восстановлена. Заказ {row['order_key']}.",row['order_key'])
    # Clear the old preorder message's ambiguity where it exists. New reminder is still sent for a push notification.
    if row['kind']=='reminder' and row['part']==1:
        try:
            with db_conn() as conn, conn.cursor() as cur:
                cur.execute("SELECT telegram_message_id,chat_id,body FROM notification_outbox WHERE group_key=? AND part=1 AND delivered_at IS NOT NULL",('preorder:'+row['order_key'],))
                old=cur.fetchone()
            if old:
                bot.edit_message_text(old['body']+'\n\n➡️ Время приготовления наступило. См. напоминание с тем же номером заказа.',old['chat_id'],old['telegram_message_id'])
        except Exception as exc: report_error('edit_preorder',exc)

def next_notification_wait(cap):
    now=time.time()
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT min(MAX(n.available_at,COALESCE(n.lease_until,0))) AS due
          FROM notification_outbox n WHERE n.delivered_at IS NULL AND n.terminal=0
          AND NOT EXISTS (SELECT 1 FROM notification_outbox p WHERE p.group_key=n.group_key AND p.part<n.part AND p.delivered_at IS NULL AND p.terminal=0)""")
        due=cur.fetchone()['due']
    return cap if due is None else min(cap,max(1.,due-now))

def outbox_loop():
    idle=0
    while True:
        OUTBOX_WAKE.clear() # clear BEFORE querying so a concurrent commit is not lost
        try:
            heartbeat('outbox'); row=claim_notification()
            if row:
                idle=0; deliver_notification(row); time.sleep(.15)
            else:
                cap=OUTBOX_IDLE_STEPS[min(idle,len(OUTBOX_IDLE_STEPS)-1)]
                idle+=1; OUTBOX_WAKE.wait(next_notification_wait(cap))
        except Exception as e:
            report_error('outbox',e); OUTBOX_WAKE.wait(5)

# === STORAGE: exact volume readings supplied by administrator, never inferred from DB size ===
def meta_read(cur,key,default=None):
    cur.execute('SELECT value FROM calido_meta WHERE key=?',(key,)); row=cur.fetchone()
    return row['value'] if row else default

ops_cache_lock = threading.Lock()
ops_cache_data = None
ops_cache_ts = 0.
ops_cache_gen = 0
OPS_CACHE_TTL = 5

def invalidate_ops_cache():
    global ops_cache_ts, ops_cache_gen
    with ops_cache_lock:
        ops_cache_ts = 0.
        ops_cache_gen += 1

def cached_public_state(now=None):
    global ops_cache_data, ops_cache_ts
    now = time.time() if now is None else now
    with ops_cache_lock:
        if ops_cache_data is not None and time.monotonic() - ops_cache_ts < OPS_CACHE_TTL:
            locked_flag, raw_ops = ops_cache_data
            enabled = ORDERS_ENABLED and not DISK_FAULT.is_set() and not locked_flag
            active_ops = {'load': {}, 'service': {}}
            for group in ('bar', 'kitchen'):
                l = raw_ops.get('load', {}).get(group, {})
                if l.get('until', 0) > now and l.get('extra') in (5, 10, 20):
                    active_ops['load'][group] = l
                v = raw_ops.get('service', {}).get(group, {})
                if v.get('until', 0) > now:
                    active_ops['service'][group] = v
            return enabled, active_ops
        gen = ops_cache_gen
    with db_conn(http=True, readonly=True) as conn, conn.cursor() as cur:
        locked_flag = storage_locked(cur)
        raw_ops = ops_state(cur, now)
    with ops_cache_lock:
        if gen == ops_cache_gen:
            ops_cache_data = (locked_flag, raw_ops)
            ops_cache_ts = time.monotonic()
    return (ORDERS_ENABLED and not DISK_FAULT.is_set() and not locked_flag), public_ops(raw_ops)

def meta_write(cur,key,value):
    cur.execute('INSERT INTO calido_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value',(key,str(value)))
    if key in ('operations_v220', 'storage_block'):
        TX_EVENTS.invalidate_ops = True

# Operational controls are persisted, with a shared lock at invoice creation/pre-checkout.
OPS_LOCK=614321781

def ops_state(cur,now=None):
    now=time.time() if now is None else now
    raw=json.loads(meta_read(cur,'operations_v220','{}'))
    result={'load':{},'service':{},'test_until':0}
    for group in ('bar','kitchen'):
        l=raw.get('load',{}).get(group,{})
        if l.get('until',0)>now and l.get('extra') in (5,10,20): result['load'][group]=l
        v=raw.get('service',{}).get(group,{})
        if v.get('until',0)>now: result['service'][group]=v
    if raw.get('test_until',0)>now: result['test_until']=raw['test_until']
    return result

def public_ops(state):
    return {k:state[k] for k in ('load','service')}

def check_service(state,items):
    for i in items:
        group='bar' if i['is_drink'] else 'kitchen'
        if group in state['service']: raise BadRequest('Приём заказов '+('на напитки' if group=='bar' else 'по кухне')+' временно приостановлен. Корзина сохранена.')

def adjusted_prep(items,state,mode,target,now):
    fast=sum(i['count'] for i in items if i['prod_id'] in FAST_DRINK_IDS)
    drinks=sum(i['count'] for i in items if i['is_drink']); food=sum(i['count'] for i in items if not i['is_drink'])
    bar=prep_minutes(fast,drinks-fast,0) if drinks else 0
    kitchen=prep_minutes(0,0,food) if food else 0
    dt=saratov_now(now); r=schedule_rules(dt)
    start=max(r['drinks_open'],r['kitchen_open']) if food else r['drinks_open']
    start_ts=dt.replace(hour=start//60,minute=start%60,second=0,microsecond=0).timestamp()
    end=None
    if mode=='fixed' and isinstance(target,str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',target):
        h,m=map(int,target.split(':'));end=dt.replace(hour=h,minute=m,second=0,microsecond=0).timestamp()
    for group,base in [('bar',bar),('kitchen',kitchen)]:
        v=state['load'].get(group,{})
        extra=v.get('extra',0)
        prep_start=end-base*60 if end is not None else max(now,start_ts)
        if base and extra and prep_start<v.get('until',0):
            if group=='bar': bar+=extra
            else: kitchen+=extra
    return max(5,bar,kitchen)

def order_staff_chat(o):
    return o.get('staff_chat_id') or orders_chat()

def order_test_prefix(o):
    return '🧪 ТЕСТОВЫЙ ЗАКАЗ\n' if o.get('test_order') else ''

def storage_sample(cur):
    try:
        d=json.loads(meta_read(cur,'storage_volume','null'))
        if not isinstance(d,dict) or not 0<=d['used']<=d['total'] or d['total']<=0: return None
        return d
    except (ValueError,TypeError,KeyError): return None

def storage_locked(cur):
    return DISK_FAULT.is_set() or meta_read(cur,'storage_block','0')=='1'

def accepting_orders(cur=None):
    if not ORDERS_ENABLED or DISK_FAULT.is_set(): return False
    if cur is not None:
        return not storage_locked(cur)
    try:
        enabled, _ = cached_public_state()
        return enabled
    except (Busy,sqlite3.Error,OSError): return False

def wal_size(cur=None):
    try:
        return os.path.getsize(DB_PATH + '-wal')
    except OSError:
        return 0

def disk_volume_stats():
    try:
        st = os.statvfs(os.path.dirname(os.path.abspath(DB_PATH)))
        total = st.f_frsize * st.f_blocks
        avail = st.f_frsize * st.f_bavail
        used = max(0, total - avail)
        if total > 0:
            return {'used': used, 'total': total}
    except (AttributeError, OSError):
        pass
    return None

def table_row_counts(cur):
    tables = ('orders', 'payments', 'payment_refunds', 'order_events', 'admin_audit', 'sessions', 'notification_outbox', 'technical_errors', 'stop_list', 'calido_meta', 'monitor_alerts')
    rows = []
    for t in tables:
        cur.execute(f'SELECT count(*) AS n FROM {t}')
        rows.append({'relname': t, 'n': cur.fetchone()['n']})
    rows.sort(key=lambda r: r['n'], reverse=True)
    return rows

def storage_auto_resumes_24h(cur, now):
    try:
        arr = json.loads(meta_read(cur, 'storage_auto_resumes', '[]'))
        if not isinstance(arr, list):
            return []
        return [float(x) for x in arr if isinstance(x, (int, float)) and now - 86400 <= float(x) <= now + 60]
    except (ValueError, TypeError):
        return []

def storage_probe_write():
    # Prove that the actual container volume/quota next to DB_PATH accepts a 1 MiB fsynced write.
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    probe_path = os.path.join(parent, '.calido.storage.probe')
    fd = None
    try:
        os.makedirs(parent, exist_ok=True)
        fd = os.open(probe_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        chunk = b'\x00' * 65536
        remaining = STORAGE_PROBE_BYTES
        while remaining > 0:
            part = chunk if remaining >= len(chunk) else chunk[:remaining]
            written = os.write(fd, part)
            if written <= 0:
                return False
            remaining -= written
        os.fsync(fd)
        os.close(fd)
        fd = None
        return True
    except OSError as e:
        detect_disk_fault(e)
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if os.path.exists(probe_path):
                os.unlink(probe_path)
        except OSError:
            pass

def storage_report(cur,details=False):
    size=db_file_size()
    wal=wal_size(cur)
    sample=storage_sample(cur)
    disk=disk_volume_stats()
    text=f'База SQLite ({DB_PATH}): {size/1e6:.2f} МБ\nWAL: {wal/1e6:.2f} МБ'
    if disk:
        pct=100*disk['used']/disk['total']
        text+=f'\nДиск контейнера: {disk["used"]/1e6:.1f}/{disk["total"]/1e6:.1f} МБ ({pct:.1f}%)'
    if sample:
        age=max(0,time.time()-sample['at']); pct=100*sample['used']/sample['total']
        text+=f'\nТом (ручной замер): {sample["used"]/1e6:.1f}/{sample["total"]/1e6:.1f} МБ ({pct:.1f}%), возраст {age/60:.0f} мин.'
        if age>STORAGE_FRESH: text+=' — устарел'
    locked = storage_locked(cur)
    source = meta_read(cur, 'storage_block_source', '')
    with _disk_fault_lock:
        streak = _storage_recovery_streak
        mem_reason = _last_disk_fault_reason
    if locked:
        if source == 'auto_disk_fault':
            reason = meta_read(cur, 'storage_fault_reason', '') or mem_reason or 'disk_full'
            status_str = f'БЛОКИРОВКА (автосбой: {reason}; автопроверка {streak}/{STORAGE_RECOVERY_CHECKS})'
        elif source == 'flap_limit':
            status_str = 'БЛОКИРОВКА (повторные сбои за 24 ч — требуется ручное снятие)'
        else:
            status_str = 'БЛОКИРОВКА (ручная / порог тома)'
    else:
        status_str = 'не активирована'
    text+='\nЗащита хранилища: '+status_str
    fault_at_raw = meta_read(cur, 'storage_fault_at', '')
    fault_reason = meta_read(cur, 'storage_fault_reason', '')
    if fault_at_raw:
        try:
            text+=f'\nПоследний сбой диска: {saratov_now(float(fault_at_raw)).strftime("%d.%m %H:%M")} ({fault_reason or "disk_full"})'
        except ValueError:
            pass
    backup=meta_read(cur,'backup_last')
    try:
        d=json.loads(backup or 'null'); age=max(0,time.time()-d['at'])/3600
        text+=f'\nЛокальная копия: {age:.1f} ч назад, {d["bytes"]/1e6:.2f} МБ; архив проверен локальным скриптом.'
    except (TypeError,ValueError,KeyError): text+='\nЛокальная копия: нет подтверждения.'
    cleanup=meta_read(cur,'cleanup_last')
    if cleanup: text+='\nПоследняя очистка: '+cleanup
    if details:
        text+='\nЗаписей в таблицах:\n'+'\n'.join(f'{r["relname"]}: {r["n"]}' for r in table_row_counts(cur))
    return text

def storage_monitor(cur,now):
    size=db_file_size(); heartbeat('db_size',size)
    heartbeat('wal_size',wal_size(cur))
    monitor_condition(cur,'db_size',size>=400*1024*1024,'⚠️ Размер базы превысил 400 МиБ. Проверьте свободное место на диске.','✅ Размер базы ниже порога.',now)
    if now-float(meta_read(cur,'storage_tables_at','0'))>=86400:
        meta_write(cur,'storage_tables',json.dumps(table_row_counts(cur))); meta_write(cur,'storage_tables_at',now)
    if DISK_FAULT.is_set():
        with _disk_fault_lock:
            fault_ts = _last_disk_fault_ts or now
            fault_reason = _last_disk_fault_reason or 'disk_full'
        was_blocked = meta_read(cur, 'storage_block', '0') == '1'
        prev_source = meta_read(cur, 'storage_block_source', '')
        meta_write(cur,'storage_block','1')
        if not was_blocked or prev_source == 'auto_disk_fault':
            meta_write(cur,'storage_block_source','auto_disk_fault')
        meta_write(cur,'storage_fault_at',f'{fault_ts:.3f}')
        meta_write(cur,'storage_fault_reason',fault_reason)
    sample=storage_sample(cur)
    if sample and now-sample['at']<=STORAGE_FRESH:
        pct=100*sample['used']/sample['total']
        if pct>=95:
            meta_write(cur,'storage_block','1')
            meta_write(cur,'storage_block_source','manual_volume')
        for threshold in (70,85,95):
            monitor_condition(cur,'volume_'+str(threshold),pct>=threshold,f'⚠️ Хранилище достигло {threshold}% (ручной замер).',f'✅ Хранилище ниже {threshold}%.',now)
    fault_reason = meta_read(cur, 'storage_fault_reason', '')
    alert_msg = f'🚨 Приём новых заказов заблокирован защитой хранилища ({fault_reason or "порог диска"}). /storage'
    monitor_condition(cur,'storage_block',storage_locked(cur),alert_msg,'✅ Блокировка хранилища снята.',now)

def try_storage_auto_recovery(now):
    global _storage_recovery_streak
    with db_conn(readonly=True) as conn, conn.cursor() as cur:
        if not storage_locked(cur):
            with _disk_fault_lock:
                _storage_recovery_streak = 0
            return False
        source = meta_read(cur, 'storage_block_source', '')
        if source != 'auto_disk_fault':
            return False
        sample = storage_sample(cur)
        if sample and now - sample['at'] <= STORAGE_FRESH and sample['used'] * 100 >= 85 * sample['total']:
            with _disk_fault_lock:
                _storage_recovery_streak = 0
            return False
        resumes = storage_auto_resumes_24h(cur, now)
        try:
            persisted_fault_at = float(meta_read(cur, 'storage_fault_at', '0') or '0')
        except ValueError:
            persisted_fault_at = 0.
    # Anti-flap circuit breaker: after 2 auto-recoveries within 24h, require manual inspection.
    if len(resumes) >= STORAGE_AUTO_RESUME_MAX_24H:
        with db_conn() as conn, conn.cursor() as cur:
            if meta_read(cur, 'storage_block_source', '') == 'auto_disk_fault':
                meta_write(cur, 'storage_block_source', 'flap_limit')
                admin_notice(cur, f'storage-flap:{int(now//3600)}', f'🚨 Хранилище сбоило повторно ({len(resumes)} автовосстановления за 24 ч). Автовосстановление отключено — проверьте Bothost и снимите блокировку вручную: /storage')
        return False
    with _disk_fault_lock:
        last_fault = max(_last_disk_fault_ts, persisted_fault_at)
    if now - last_fault < STORAGE_RECOVERY_MIN_QUIET:
        with _disk_fault_lock:
            _storage_recovery_streak = 0
        return False
    if db_file_size() >= 400 * 1024 * 1024:
        with _disk_fault_lock:
            _storage_recovery_streak = 0
        return False
    disk = disk_volume_stats()
    if not disk or disk['used'] * 100 >= 85 * disk['total'] or (disk['total'] - disk['used']) < STORAGE_MIN_FREE_BYTES:
        with _disk_fault_lock:
            _storage_recovery_streak = 0
        return False
    # Real 1 MiB write+fsync probe outside DB lock.
    if not storage_probe_write():
        with _disk_fault_lock:
            _storage_recovery_streak = 0
        return False
    # Verify SQLite structural integrity.
    try:
        with db_conn(readonly=True) as conn, conn.cursor() as cur:
            cur.execute('PRAGMA quick_check')
            rows = cur.fetchall()
            if len(rows) != 1 or list(rows[0].values())[0] != 'ok':
                raise RuntimeError('quick_check failed')
    except Exception as e:
        report_error('storage_recovery_check', e)
        with _disk_fault_lock:
            _storage_recovery_streak = 0
        return False
    with _disk_fault_lock:
        if _last_disk_fault_ts > last_fault:
            _storage_recovery_streak = 0
            return False
        _storage_recovery_streak += 1
        streak = _storage_recovery_streak
        quiet = now - max(_last_disk_fault_ts, persisted_fault_at)
    if streak < STORAGE_RECOVERY_CHECKS or quiet < STORAGE_RECOVERY_UNLOCK_QUIET:
        return False
    # All checks passed 3 times in a row — atomically resume order acceptance.
    with db_conn() as conn, conn.cursor() as cur:
        if meta_read(cur, 'storage_block_source', '') != 'auto_disk_fault':
            return False
        with _disk_fault_lock:
            if now - max(_last_disk_fault_ts, persisted_fault_at) < STORAGE_RECOVERY_UNLOCK_QUIET:
                _storage_recovery_streak = 0
                return False
            DISK_FAULT.clear()
            _storage_recovery_streak = 0
        reason = meta_read(cur, 'storage_fault_reason', 'disk_fault')
        resumes = storage_auto_resumes_24h(cur, now) + [now]
        meta_write(cur, 'storage_block', '0')
        meta_write(cur, 'storage_block_source', '')
        meta_write(cur, 'storage_auto_resumes', json.dumps(resumes))
        audit(cur, 0, 'storage_auto_resume', reason)
        pct = 100 * disk['used'] / disk['total']
        recovery_msg = f'✅ Хранилище стабильно (3/3 проверки: запись 1 МБ, целостность БД OK, диск {pct:.1f}%). Защитная блокировка снята автоматически — приём заказов возобновлён.'
        monitor_condition(cur, 'storage_block', False, '', recovery_msg, now)
    log.info('storage_auto_resumed reason=%s', reason)
    return True
    try: age=now-json.loads(meta_read(cur,'backup_last','null'))['at']
    except (ValueError,TypeError,KeyError):
        first=meta_read(cur,'backup_monitor_since')
        if first is None: meta_write(cur,'backup_monitor_since',now); first=now
        age=now-float(first)
    for hours in (26,48,72):
        monitor_condition(cur,'backup_'+str(hours),age>hours*3600,f'⚠️ Нет подтверждённой резервной копии более {hours} ч.','✅ Резервное копирование актуализировано.',now)

# === API FLASK ===
app=Flask(__name__)
app.config['MAX_CONTENT_LENGTH']=65536
CORS(app,resources={r'/*':{'origins':[FRONTEND_ORIGIN]}},allow_headers=['Content-Type','X-Telegram-Init-Data','X-Calido-Session'],methods=['GET','POST','OPTIONS'])

def api_error(message,status,code=None):
    response=jsonify(ok=False,error=message,code=code or 'error',server_time=time.time())
    if status==429: response.headers['Retry-After']='15'
    return response,status

@app.before_request
def limits_before_request():
    if request.method=='OPTIONS': return None
    ip=client_ip(); path=request.path
    if not take_rate(('global_http',),1200): return api_error('Сервер занят. Повторите позже.',429,'rate_limit')
    lim={'/stoplist':120,'/menu':120,'/session':60,'/create_order':120,'/order_status':240,'/payment_status':240,'/sync':300}.get(path,120)
    if not take_rate(('ip',path,ip),lim): return api_error('Слишком много запросов. Корзина сохранена.',429,'rate_limit')
    return None

@app.after_request
def secure_response(response):
    response.headers['Cache-Control']='no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='no-referrer'
    response.headers['X-Frame-Options']='DENY'
    response.headers['Content-Security-Policy']="default-src 'none'; frame-ancestors 'none'"
    return response

@app.errorhandler(AuthError)
def auth_error(e):
    # Fixed endpoint names and diagnostic codes only; no tokens, initData, user IDs, or headers.
    endpoint=request.endpoint or 'unknown'
    if take_rate(('auth_diag',endpoint,e.reason),6,60):
        log.warning('auth_rejected: endpoint=%s reason=%s',endpoint,e.reason)
    return api_error(str(e),401,'auth')
@app.errorhandler(BadRequest)
def bad_request(e): return api_error(str(e),400,'validation')
@app.errorhandler(Conflict)
def conflict_error(e): return api_error(str(e),409,'conflict')
@app.errorhandler(Busy)
def busy_error(e): return api_error(str(e),503,'busy')
@app.errorhandler(413)
def too_large(e): return api_error('Слишком большой запрос.',413,'too_large')
@app.errorhandler(Exception)
def unhandled(e):
    if isinstance(e,HTTPException): return api_error('Ошибка запроса.',e.code or 500)
    report_error('http_'+request.endpoint if request.endpoint else 'http',e)
    return api_error('Сервер временно недоступен. Корзина сохранена.',503,'unavailable')

@app.route('/',methods=['GET'])
def index(): return 'Calido Server is running!',200

@app.route('/menu',methods=['GET'])
def menu_api():
    return jsonify(ok=True,catalog=CATALOG,catalog_version=CATALOG_VERSION,server_time=time.time(),orders_enabled=accepting_orders())

@app.route('/stoplist',methods=['GET'])
def stoplist_api():
    return jsonify(ok=True,stoplist=sorted(cached_stoplist()),server_time=time.time(),orders_enabled=accepting_orders())

@app.route('/session',methods=['POST'])
def create_session():
    user,ih=verify_init_data(request.headers.get('X-Telegram-Init-Data',''))
    if not take_rate(('auth_user',user['id']),8): return api_error('Слишком много попыток авторизации.',429,'rate_limit')
    data=request.get_json(silent=True)
    if data is None: data={}
    if not isinstance(data,dict): raise BadRequest('Некорректная авторизация.')
    supplied=data.get('retry_token')
    if supplied is not None and (not isinstance(supplied,str) or not re.fullmatch(r'[0-9a-f]{64}',supplied)):
        raise BadRequest('Некорректный токен авторизации.')
    raw=supplied or secrets.token_urlsafe(36); now=time.time(); expires=now+SESSION_MAX
    try:
        with db_conn(http=True) as conn, conn.cursor() as cur:
            cur.execute('''INSERT INTO sessions(token_hash,init_hash,chat_id,user_json,created_at,last_seen,expires_at)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(init_hash) DO NOTHING RETURNING token_hash''',
                (sha(raw),ih,user['id'],Json(user),now,now,now+SESSION_MAX))
            if not cur.fetchone():
                cur.execute('SELECT * FROM sessions WHERE init_hash=?',(ih,)); old=cur.fetchone()
                if not (supplied and old and hmac.compare_digest(old['token_hash'],sha(raw)) and old['chat_id']==user['id'] and not old['revoked'] and old['expires_at']>now and old['last_seen']>now-SESSION_IDLE):
                    raise AuthError('Данные открытия меню уже использованы. Закройте меню и откройте заново.','init_reused')
                expires=old['expires_at']
    except sqlite3.IntegrityError:
        raise AuthError('Токен авторизации уже использован. Откройте меню заново.','token_conflict')
    if take_rate(('auth_diag','created'),6,60):
        log.info('auth_session_created')
    return jsonify(ok=True,token=raw,user=user,expires_at=expires,server_time=now)

@app.route('/session/logout',methods=['POST'])
def logout_session():
    raw=request.headers.get('X-Calido-Session',''); session_user()
    with db_conn(http=True) as conn, conn.cursor() as cur:
        cur.execute('UPDATE sessions SET revoked=1 WHERE token_hash=?',(sha(raw),))
    return jsonify(ok=True)

def read_json():
    data=request.get_json(silent=True)
    if not isinstance(data,dict): raise BadRequest('Некорректный формат запроса.')
    return data

def valid_op(value): return isinstance(value,str) and bool(re.fullmatch(r'[a-zA-Z0-9_-]{20,80}',value))

def lock_user(cur,uid):
    # SQLite transactions are already serialized via _db_lock + BEGIN IMMEDIATE.
    return None

def order_public(row,include_invoice=False):
    data={k:row.get(k) for k in ('order_key','order_no','status','ready_label','target_hhmm','target_at','total_sum','paid_time','paid_at','ready_at','short_items','created_at','customer_received_at','refund_minor','refund_hold','refund_decision','test_order')}
    data['payment_confirmed']=bool(row.get('paid_at')) and row.get('status') in ('scheduled','cooking','ready')
    if include_invoice and row['status']=='pending' and time.time()-row['created_at']<INVOICE_TTL:
        data['invoice_link']=row.get('invoice_link')
    return data

def existing_order(cur,uid,op):
    cur.execute('SELECT * FROM orders WHERE chat_id=? AND operation_id=?',(uid,op)); return cur.fetchone()

def order_result(row):
    return jsonify(ok=True,order=order_public(row,True),order_key=row['order_key'],invoice_link=order_public(row,True).get('invoice_link'),total_sum=row['total_sum'],server_time=time.time())

@app.route('/create_order',methods=['POST'])
def create_order():
    user=session_user(); uid=user['id']
    if not take_rate(('create',uid),4): return api_error('Слишком много запросов. Корзина сохранена.',429,'rate_limit')
    if not invoice_slots.acquire(blocking=False): raise Busy('Сервер оплаты занят. Повторите попытку.')
    try:
        data=read_json(); op=data.get('operation_id')
        if not valid_op(op): raise BadRequest('Некорректный идентификатор операции.')
        # Idempotency fingerprint is based on the unchanged submitted request, not the current catalogue.
        requested={k:data.get(k) for k in ('items','target_hhmm','target_mode','catalog_version','expected_total')}
        if 'expected_prep' in data: requested['expected_prep']=data['expected_prep']
        fingerprint=sha(canonical_json(requested)); claim=uuid.uuid4().hex; now=time.time()
        with db_conn(http=True) as conn,conn.cursor() as cur:
            lock_user(cur,uid)
            row=existing_order(cur,uid,op)
            cur.execute("SELECT 1 FROM orders WHERE chat_id=? AND operation_id IS NOT ? AND status='pending' AND invoice_lease>? LIMIT 1",(uid,op,now))
            if cur.fetchone(): return api_error('Другой счёт ещё создаётся. Повторите немного позже.',409,'invoice_creating')
            if row:
                if row['request_hash']!=fingerprint: raise Conflict('Эта операция уже относится к другой корзине.')
                if row['status']=='pending' and now-row['created_at']<INVOICE_TTL:
                    ops=ops_state(cur,now); check_service(ops,row['items_json'])
                    if adjusted_prep(row['items_json'],ops,row['target_mode'],row['target_hhmm'],now)!=row['prep_minutes']:
                        cur.execute("UPDATE orders SET status='expired',updated_at=? WHERE order_key=? RETURNING *",(now,row['order_key'])); row=cur.fetchone(); order_event(cur,row['order_key'],'pending','expired',uid,'load_changed')
                if row['status']!='pending' or row['invoice_link'] or now-row['created_at']>=INVOICE_TTL:
                    return order_result(row)
                if not accepting_orders(cur): raise Busy('Приём новых заказов временно приостановлен.')
                cur.execute("SELECT 1 FROM orders WHERE chat_id=? AND status='payment_processing' LIMIT 1",(uid,))
                if cur.fetchone(): return api_error('Предыдущий платёж ещё обрабатывается.',409,'payment_processing')
                if row.get('invoice_lease') and row['invoice_lease']>now: return api_error('Счёт создаётся. Повторите запрос чуть позже.',409,'invoice_creating')
                cur.execute('UPDATE orders SET invoice_lease=?,invoice_claim=? WHERE order_key=?',(now+35,claim,row['order_key']))
            else:
                if not accepting_orders(cur): raise Busy('Приём новых заказов временно приостановлен.')
                cur.execute("SELECT order_key FROM orders WHERE chat_id=? AND status='payment_processing' LIMIT 1",(uid,))
                if cur.fetchone(): return api_error('Предыдущий платёж ещё обрабатывается. Проверьте статус или обратитесь к администратору.',409,'payment_processing')
                if data.get('catalog_version')!=CATALOG_VERSION: return api_error('Меню изменилось. Проверьте корзину перед оплатой.',409,'catalog_changed')
                items,total,prep,food=normalize_items(data.get('items'))
                ops=ops_state(cur,now); check_service(ops,items)
                if type(data.get('expected_total')) is not int or data['expected_total']!=total: return api_error('Стоимость изменилась. Проверьте корзину перед оплатой.',409,'catalog_changed')
                stopped=strict_stoplist(cur,True)
                for i in items:
                    if i['prod_id'] in stopped: raise BadRequest('Позиция «'+MENU_CATALOG[i['prod_id']]['title']+'» сейчас отсутствует.')
                mode=data.get('target_mode')
                if mode not in ('asap','fixed'): raise BadRequest('Выберите время готовности.')
                prep=adjusted_prep(items,ops,mode,data.get('target_hhmm'),now)
                if 'expected_prep' in data and (type(data['expected_prep']) is not int or data['expected_prep']!=prep): return api_error('Время приготовления изменилось. Обновите корзину перед оплатой.',409,'load_changed')
                target,target_at,delayed,label=validate_schedule(data.get('target_hhmm'),mode,prep,food,saratov_now(now))
                key='o_'+uuid.uuid4().hex; receipt=receipt_text(items,label,total)
                short=', '.join(f"{i['title']} × {i['count']}" for i in items)
                order_no=next_order_no(cur)
                is_test=uid==ADMIN_ID and ops['test_until']>now
                staff_chat=ADMIN_ID if is_test else orders_chat()
                cur.execute('''INSERT INTO orders(order_key,order_no,chat_id,status,text,structured_receipt,ready_label,target_hhmm,target_at,target_mode,
                    prep_minutes,is_delayed,has_food,total_sum,short_items,prod_ids,items_json,operation_id,request_hash,catalog_version,
                    invoice_lease,invoice_claim,test_order,staff_chat_id,created_at,updated_at)
                    VALUES (?,?,?,'pending',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *''',
                    (key,order_no,uid,user_label(user)+receipt,receipt,label,target,target_at,mode,prep,delayed,food,total,short,json.dumps([i['prod_id'] for i in items]),Json(items),op,fingerprint,CATALOG_VERSION,now+35,claim,is_test,staff_chat,now,now))
                row=cur.fetchone()
                order_event(cur,key,None,'pending',uid,'created')
        # Invoice link creation is outside the transaction; retry can create another link with the same payload,
        # but the pre-checkout reservation prevents paying both links.
        items=row['items_json']; key=row['order_key']
        prices=[LabeledPrice(label=f"{i['title']} ×{i['count']}"[:32],amount=i['price']*i['count']*100) for i in items]
        fiscal=[{'description':i['title'][:128],'quantity':f"{i['count']}.00",'amount':{'value':f"{i['price']}.00",'currency':'RUB'},'vat_code':YOOKASSA_VAT_CODE,'payment_mode':'full_payment','payment_subject':'commodity'} for i in items]
        try:
            link=bot.create_invoice_link(title='Заказ в Calido Coffee',description=f"Самовывоз (Рабочая, 49) • {row['ready_label']} • №{row['order_no']}",payload=key,
                provider_token=PAYMENT_TOKEN,currency='RUB',prices=prices,provider_data=json.dumps({'receipt':{'items':fiscal}},ensure_ascii=False),need_email=True,send_email_to_provider=True)
        except Exception as e:
            report_error('invoice_create',e)
            # The outcome may be unknown. Keep the same operation and wait for its lease before retrying.
            return api_error('Не удалось получить счёт. Повторите попытку с той же корзиной.',503,'invoice_unknown')
        with db_conn(http=True) as conn,conn.cursor() as cur:
            lock_user(cur,uid)
            cur.execute('''UPDATE orders SET invoice_link=?,invoice_lease=NULL,invoice_claim=NULL,updated_at=?
                WHERE order_key=? AND invoice_claim=? AND status='pending' RETURNING *''',(link,time.time(),key,claim))
            saved=cur.fetchone()
            if not saved:
                cur.execute('SELECT * FROM orders WHERE order_key=?',(key,)); saved=cur.fetchone()
                if not saved: raise Conflict('Срок действия счёта истёк.')
                return order_result(saved)
            # Only expire other still-pending invoices after a new link exists. Never expire processing payments.
            cur.execute("UPDATE orders SET status='expired',updated_at=? WHERE chat_id=? AND order_key<>? AND status='pending' RETURNING order_key",(time.time(),uid,key))
            for old in cur.fetchall(): order_event(cur,old['order_key'],'pending','expired',uid,'new_invoice')
            return order_result(saved)
    finally: invoice_slots.release()

@app.route('/payment_status',methods=['GET'])
def payment_status():
    user=session_user(); uid=user['id']
    if not take_rate(('status',uid),20): return api_error('Слишком много запросов.',429,'rate_limit')
    op=request.args.get('operation_id',''); key=request.args.get('order_key','')
    if not valid_op(op) and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',key): raise BadRequest('Некорректный идентификатор.')
    with db_conn(http=True, readonly=True) as conn,conn.cursor() as cur:
        if valid_op(op): cur.execute('SELECT * FROM orders WHERE chat_id=? AND operation_id=?',(uid,op))
        else: cur.execute('SELECT * FROM orders WHERE chat_id=? AND order_key=?',(uid,key))
        row=cur.fetchone()
        reviewed=False
        if row and row['status']=='payment_review':
            cur.execute("SELECT count(*) AS n,count(*) FILTER (WHERE resolved_at IS NULL) AS unresolved FROM payments WHERE order_key=?",(row['order_key'],))
            check=cur.fetchone(); reviewed=bool(check['n'] and not check['unresolved'])
    if row and row['status']=='pending' and time.time()-row['created_at']>=INVOICE_TTL:
        result=order_public(row); result['status']='expired'
    else: result=order_public(row,True) if row else None
    if result is not None: result['review_resolved']=reviewed
    return jsonify(ok=True,order=result,server_time=time.time())

def status_data(uid,now,cur=None):
    if cur is None:
        with db_conn(http=True, readonly=True) as conn,conn.cursor() as c: return status_data(uid,now,c)
    cur.execute('''SELECT * FROM orders WHERE chat_id=? AND status IN ('scheduled','cooking','ready')
        AND customer_received_at IS NULL AND paid_at>? AND (status<>'ready' OR ready_at>? OR refund_hold) ORDER BY CASE WHEN COALESCE(refund_decision,'')='cancel' THEN 5 WHEN refund_hold THEN 4 WHEN status='ready' THEN 0 WHEN target_at<? THEN 1 WHEN status='cooking' THEN 2 ELSE 3 END,COALESCE(target_at,paid_at),order_no LIMIT 100''',(uid,now-43200,now-2700,now)); rows=cur.fetchall(); row=rows[0] if rows else None
    cur.execute("SELECT order_key,order_no,status,total_sum,operation_id FROM orders WHERE chat_id=? AND status='payment_processing' ORDER BY processing_at DESC LIMIT 1",(uid,)); processing=cur.fetchone()
    return dict(active_order=order_public(row) if row else None,active_orders=[order_public(o) for o in rows],processing=dict(processing) if processing else None)

@app.route('/order_status',methods=['GET'])
def order_status():
    user=session_user(); uid=user['id']; now=time.time()
    if not take_rate(('status',uid),20): return api_error('Слишком много запросов.',429,'rate_limit')
    return jsonify(ok=True,server_time=now,**status_data(uid,now))

@app.route('/sync',methods=['GET'])
def sync_api():
    now=time.time(); data=dict(ok=True,server_time=now,catalog_version=CATALOG_VERSION)
    if request.args.get('version')!=CATALOG_VERSION: data['catalog']=CATALOG
    touch_th=None
    if request.args.get('status')=='1':
        # Read-only WAL checkout without contending on the SQLite write lock.
        with db_conn(http=True, readonly=True) as conn,conn.cursor() as cur:
            u, touch_th = session_user(cur, readonly=True)
            uid = u['id']
            if not take_rate(('status',uid),20): return api_error('Слишком много запросов.',429,'rate_limit')
            data.update(status_data(uid,now,cur))
            data['orders_enabled']=ORDERS_ENABLED and not storage_locked(cur)
            data['operations']=public_ops(ops_state(cur,now))
    else:
        enabled, ops = cached_public_state(now)
        data['orders_enabled']=enabled
        data['operations']=ops
    if touch_th:
        _touch_session_async(touch_th, now)
    if request.args.get('stop')=='1': data['stoplist']=sorted(cached_stoplist())
    return jsonify(**data)

@app.route('/order_received',methods=['POST'])
def order_received():
    user=session_user(); uid=user['id']
    if not take_rate(('received',uid),10): return api_error('Слишком много запросов. Повторите позже.',429,'rate_limit')
    body=request.get_json(silent=True)
    key=body.get('order_key') if isinstance(body,dict) else None
    if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',key): raise BadRequest('Некорректный идентификатор заказа.')
    now=time.time()
    with db_conn(http=True) as conn,conn.cursor() as cur:
        cur.execute('SELECT order_key,status,paid_at,customer_received_at,refund_hold,refund_decision FROM orders WHERE order_key=? AND chat_id=?',(key,uid))
        o=cur.fetchone()
        if not o: return api_error('Заказ не найден.',404,'not_found')
        if o['paid_at'] is None or o['status'] not in ('cooking','ready') or o['refund_hold'] or o['refund_decision']=='cancel':
            raise Conflict('Подтвердить получение этого заказа пока нельзя.')
        received=o['customer_received_at']
        if received is None:
            cur.execute('UPDATE orders SET customer_received_at=? WHERE order_key=? AND chat_id=?',(now,key,uid))
            order_event(cur,key,o['status'],o['status'],uid,'customer_received')
            received=now
    return jsonify(ok=True,order_key=key,customer_received_at=received,server_time=now)

# === ПЛАТЁЖНЫЕ СОБЫТИЯ TELEGRAM ===
def answer_checkout(query,ok,reason=''):
    try:
        if ok: bot.answer_pre_checkout_query(query.id,ok=True)
        else: bot.answer_pre_checkout_query(query.id,ok=False,error_message=reason[:180] or 'Оплата временно недоступна.')
    except Exception as e:
        # A network timeout is ambiguous. Never undo a processing reservation automatically.
        report_error('precheckout_answer',e)

def checkout(query):
    reason=''; ok=False; now=time.time()
    try:
        if not ORDERS_ENABLED: raise BadRequest('Приём новых заказов временно приостановлен.')
        uid=query.from_user.id; key=query.invoice_payload
        with db_conn() as conn,conn.cursor() as cur:
            lock_user(cur,uid)
            cur.execute('SELECT * FROM orders WHERE order_key=?',(key,)); o=cur.fetchone()
            if not o or o['chat_id']!=uid: raise BadRequest('Заказ не найден или предназначен другому пользователю.')
            if query.currency!='RUB' or query.total_amount!=o['total_sum']*100: raise BadRequest('Сумма или валюта счёта не совпадает.')
            if o['status']=='payment_processing' and o['precheckout_id']==query.id:
                ok=True  # A redelivered *same* query may need the same answer.
            else:
                if not accepting_orders(cur): raise BadRequest('Приём новых заказов временно приостановлен.')
                if o['status']!='pending' or now-o['created_at']>=INVOICE_TTL: raise BadRequest('Счёт устарел или уже обрабатывается. Оформите заказ заново.')
                cur.execute("SELECT 1 FROM orders WHERE chat_id=? AND status='payment_processing' AND order_key<>? LIMIT 1",(uid,key))
                if cur.fetchone(): raise BadRequest('Предыдущий платёж ещё обрабатывается.')
                ids=json.loads(o['prod_ids'] or '[]')
                if not isinstance(ids,list) or not ids or any(not isinstance(x,str) or x not in MENU_CATALOG for x in ids): raise BadRequest('Состав заказа устарел.')
                stopped=strict_stoplist(cur,True)
                for pid in ids:
                    if pid in stopped: raise BadRequest('К сожалению, «'+MENU_CATALOG[pid]['title']+'» сейчас отсутствует.')
                dt=saratov_now(now)
                if o.get('target_at') and saratov_now(o['target_at']).date()!=dt.date(): raise BadRequest('Счёт относится к другому дню.')
                ops=ops_state(cur,now); check_service(ops,o['items_json'])
                current_prep=adjusted_prep(o['items_json'],ops,o['target_mode'],o['target_hhmm'],now)
                if current_prep!=o['prep_minutes']: raise BadRequest('Время приготовления изменилось. Обновите корзину и оформите новый счёт.')
                target,ts,delayed,label=validate_schedule(o['target_hhmm'],o['target_mode'],o['prep_minutes'],o['has_food'],dt)
                receipt=receipt_text(o['items_json'],label,o['total_sum'])
                prefix=o['text'].split(o['structured_receipt'],1)[0] if o['structured_receipt'] else ''
                cur.execute('''UPDATE orders SET status='payment_processing',processing_at=?,precheckout_id=?,target_hhmm=?,target_at=?,
                    ready_label=?,is_delayed=?,structured_receipt=?,text=?,updated_at=? WHERE order_key=?''',
                    (now,query.id,target,ts,label,delayed,receipt,prefix+receipt,now,key))
                order_event(cur,key,'pending','payment_processing',uid,'pre_checkout')
                ok=True
        # Must only approve after a successful durable commit.
    except BadRequest as e: ok=False; reason=str(e)
    except Exception as e: ok=False; reason='Сервис оплаты временно недоступен. Повторите позже.'; report_error('precheckout',e)
    answer_checkout(query,ok,reason)

def payment_problem(cur,payment_id,key,reason,amount_minor):
    admin_notice(cur,f'payment-issue:{payment_id}',f'⚠️ ПЛАТЁЖ ТРЕБУЕТ ПРОВЕРКИ\nЗаказ: {key or "не найден"}\nСумма: {amount_minor/100:.2f} ₽\nПричина: {reason}\nПроверьте ЮKassa. Автоматического возврата нет.',key)

def record_successful_payment(message):
    # This function raises on storage failure; polling will not acknowledge the update until it commits.
    p=message.successful_payment; uid=message.from_user.id if message.from_user else message.chat.id
    key=str(p.invoice_payload or ''); tg_id=str(p.telegram_payment_charge_id or '') or None
    provider_id=str(p.provider_payment_charge_id or '') or None
    amount=int(p.total_amount); currency=str(p.currency); now=time.time()
    raw_date=getattr(message,'date',None)
    paid_ts=float(raw_date) if isinstance(raw_date,(int,float)) and 0<raw_date<=now+60 else now
    dt=saratov_now(paid_ts)
    if not tg_id and not provider_id: raise RuntimeError('Payment without identifier')
    with db_conn() as conn,conn.cursor() as cur:
        lock_user(cur,uid)
        cur.execute('SELECT * FROM payments WHERE (telegram_charge_id=? AND ? IS NOT NULL) OR (provider_charge_id=? AND ? IS NOT NULL)',(tg_id,tg_id,provider_id,provider_id))
        matches=cur.fetchall()
        if len(matches)>1:
            for m in matches: payment_problem(cur,m['id'],key,'conflicting_payment_identifiers',amount)
            return
        existing=matches[0] if matches else None
        if existing and existing['telegram_charge_id']:
            if (existing['telegram_charge_id']==tg_id and existing['provider_charge_id'] in (None,provider_id) and existing['order_key']==key and existing['amount_minor']==amount and existing['currency']==currency and existing['chat_id']==uid):
                if provider_id and existing['provider_charge_id'] is None:
                    cur.execute('UPDATE payments SET provider_charge_id=? WHERE id=?',(provider_id,existing['id']))
                return
            payment_problem(cur,existing['id'],key,'conflicting_duplicate_event',amount); return
        cur.execute('SELECT * FROM orders WHERE order_key=?',(key,)); o=cur.fetchone()
        issue=None
        if not o: issue='order_not_found'
        elif o['chat_id']!=uid: issue='payer_mismatch'
        elif currency!=o['currency'] or amount!=o['total_sum']*100: issue='amount_or_currency_mismatch'
        elif o['paid_at'] is not None or o['status'] in ('scheduled','cooking','ready'): issue='duplicate_payment'
        elif o['status']!='payment_processing': issue='payment_without_active_reservation'
        if existing and (existing['amount_minor']!=amount or existing['currency']!=currency): issue='provider_event_mismatch'
        if existing:
            cur.execute('''UPDATE payments SET order_key=?,chat_id=?,telegram_charge_id=?,amount_minor=?,currency=?,paid_at=?,
                source='telegram+yookassa',status=?,issue=? WHERE id=? RETURNING id''',(key,uid,tg_id,amount,currency,paid_ts,'review' if issue else 'accepted',issue,existing['id']))
        else:
            cur.execute('''INSERT INTO payments(order_key,chat_id,telegram_charge_id,provider_charge_id,amount_minor,currency,paid_at,source,status,issue)
                VALUES (?,?,?,?,?,?,?,'telegram',?,?) RETURNING id''',(key,uid,tg_id,provider_id,amount,currency,paid_ts,'review' if issue else 'accepted',issue))
        payment_id=cur.fetchone()['id']
        if issue:
            if o and o['paid_at'] is None and o['chat_id']==uid:
                cur.execute("UPDATE orders SET status='payment_review',issue=?,updated_at=? WHERE order_key=?",(issue,now,key))
                order_event(cur,key,o['status'],'payment_review',uid,issue)
            payment_problem(cur,payment_id,key,issue,amount)
            enqueue(cur,f'client-review:{payment_id}',uid,'client','⚠️ Платёж получен, но заказ требует проверки. Пожалуйста, не оплачивайте его повторно. Администратор уведомлён.',key)
            return
        # A paid order must be retained and delivered even if the shop closes or the stop-list changes after approval.
        target=o.get('target_at'); remind=(target-o['prep_minutes']*60) if target else None
        scheduled=bool(o['is_delayed'] and remind and remind-now>300)
        status='scheduled' if scheduled else 'cooking'
        cur.execute('''UPDATE orders SET status=?,paid_at=?,paid_time=?,remind_at=?,payment_charge_id=?,provider_charge_id=?,
            updated_at=?,issue=NULL WHERE order_key=?''',(status,paid_ts,dt.strftime('%H:%M'),remind if scheduled else None,tg_id,provider_id,now,key))
        order_event(cur,key,o['status'],status,uid,'payment_confirmed')
        order_no=o['order_no']; header=f'Заказ №{order_no}\n🕒 Оплачено в {dt.strftime("%H:%M")} ({o["total_sum"]} ₽)\n\n'
        if scheduled:
            text=f'📅 ОФОРМЛЕН ПРЕДЗАКАЗ НА {o["target_hhmm"]}!\n⚠️ Готовить сейчас НЕ нужно. Напоминание в {saratov_now(remind).strftime("%H:%M")}.\n'+header+order_text(o)
            enqueue(cur,'preorder:'+key,order_staff_chat(o),'barista',order_test_prefix(o)+text,key)
        else:
            text='💸 ЗАКАЗ ОПЛАЧЕН ОНЛАЙН!\n'+header+order_text(o)
            if target and target<=now: text='⚠️ Время выдачи уже наступило.\n'+text
            enqueue(cur,'paid:'+key,order_staff_chat(o),'barista',order_test_prefix(o)+text,key,True)
        enqueue(cur,'client-paid:'+key,uid,'client',f'🔥 Оплата {o["total_sum"]} ₽ прошла успешно!\nЗаказ №{order_no}\nЖдем тебя на Рабочей, 49!\n\n🧾 Твой заказ:\n\n'+order_text(o,True),key)
        # Same transaction ensures a paid order and its outbox cannot diverge.
        try:
            stopped=strict_stoplist(cur)
            ids=json.loads(o['prod_ids'] or '[]')
            if stopped.intersection(ids): admin_notice(cur,'paid-stop:'+key,f'⚠️ Заказ №{order_no} оплачен, но позиция была добавлена в стоп-лист. Свяжитесь с бариста.',key)
        except (ValueError,TypeError): admin_notice(cur,'paid-stop:'+key,f'⚠️ Проверьте состав оплаченного заказа №{order_no}.',key)

# === ПРЕДЗАКАЗЫ И ОЧИСТКА ===
def overdue_alerts(cur,now):
    cur.execute("""SELECT * FROM orders o WHERE o.status IN ('scheduled','cooking') AND o.paid_at IS NOT NULL AND o.customer_received_at IS NULL
        AND o.refund_hold=0 AND COALESCE(o.refund_decision,'')<>'cancel' AND o.target_at<=? AND o.target_at>?
        AND NOT EXISTS (SELECT 1 FROM notification_outbox n WHERE n.event_key='late:'||o.order_key||':'||CASE WHEN o.target_at<=? THEN '30' WHEN o.target_at<=? THEN '15' ELSE '5' END||':1')
        ORDER BY o.target_at LIMIT 50""",(now-300,now-43200,now-1800,now-900))
    for o in cur.fetchall():
        mins=int((now-o['target_at'])//60); stage=30 if mins>=30 else 15 if mins>=15 else 5
        key=o['order_key']
        prev_groups=[f'late:{key}:{x}' for x in (5,15,30) if x<stage]
        if prev_groups:
            ph=','.join('?'*len(prev_groups))
            cur.execute(f"UPDATE notification_outbox SET terminal=1 WHERE order_key=? AND group_key IN ({ph}) AND delivered_at IS NULL AND lease_token IS NULL",(key,*prev_groups))
        text=order_test_prefix(o)+f'⚠️ Заказ №{o["order_no"]} задержан на {mins} мин. Проверьте готовность.'
        enqueue(cur,f'late:{key}:{stage}',ADMIN_ID if stage==30 else order_staff_chat(o),'admin' if stage==30 else 'barista',text,key)

def scheduler_loop():
    last_cleanup=0
    while True:
        SCHEDULER_WAKE.clear(); wait=5
        try:
            now=time.time(); heartbeat('scheduler')
            with db_conn() as conn,conn.cursor() as cur:
                cur.execute("SELECT * FROM orders WHERE status='scheduled' AND refund_hold=0 AND COALESCE(refund_decision,'')<>'cancel' AND remind_at<=? ORDER BY remind_at LIMIT 20",(now,))
                for o in cur.fetchall():
                    key=o['order_key']; delay=max(0,int((now-o['remind_at'])/60)); target=o.get('target_at')
                    text=f'⏰🔥 ПОРА ГОТОВИТЬ ПРЕДЗАКАЗ К {o["target_hhmm"]}!\nЗаказ №{o["order_no"]}\nОплачено онлайн: {o["total_sum"]} ₽\n'
                    if delay>=2: text+=f'⚠️ Напоминание задержалось на {delay} мин.\n'
                    if target and now>=target: text+='⚠️ Плановое время выдачи уже прошло!\n'
                    text+='\n'+order_text(o)
                    cur.execute("UPDATE notification_outbox SET terminal=1 WHERE group_key=? AND delivered_at IS NULL AND (lease_until IS NULL OR lease_until<?)",('preorder:'+key,now))
                    enqueue(cur,'reminder:'+key,order_staff_chat(o),'reminder',order_test_prefix(o)+text,key,True)
                    cur.execute("UPDATE orders SET status='cooking',remind_at=NULL,updated_at=? WHERE order_key=?",(now,key)); order_event(cur,key,'scheduled','cooking',None,'reminder_queued')
                if now-last_cleanup>=30:
                    overdue_alerts(cur,now)
                    cur.execute("UPDATE orders SET status='expired',updated_at=? WHERE status='pending' AND created_at<? RETURNING order_key",(now,now-INVOICE_TTL))
                    for o in cur.fetchall(): order_event(cur,o['order_key'],'pending','expired',None,'invoice_expired')
                    # No deletion of a reserved payment, a legacy uncertainty, or a confirmed payment.
                    cur.execute("SELECT order_key FROM orders WHERE status IN ('pending','expired') AND processing_at IS NULL AND paid_at IS NULL AND created_at<?",(now-UNPAID_RETENTION,))
                    removed_keys=[r['order_key'] for r in cur.fetchall()]
                    if removed_keys:
                        ph=','.join('?'*len(removed_keys))
                        cur.execute(f"DELETE FROM order_events WHERE order_key IN ({ph})",removed_keys)
                        cur.execute(f"DELETE FROM orders WHERE order_key IN ({ph})",removed_keys)
                    cur.execute('DELETE FROM sessions WHERE expires_at<?',(now,))
                    # Retain hashes until the session expiration (prevents replay); old technical traces have separate retention.
                cur.execute("SELECT min(remind_at) AS due FROM orders WHERE status='scheduled' AND refund_hold=0 AND COALESCE(refund_decision,'')<>'cancel'"); due=cur.fetchone()['due']
            if now-last_cleanup>=30: last_cleanup=now
            wait=min(SCHEDULER_IDLE,max(.15,last_cleanup+30-time.time()))
            if due is not None:
                remaining=due-time.time(); wait=min(wait,max(.15,remaining),5 if remaining<=15 else SCHEDULER_IDLE)
        except Exception as e: report_error('scheduler',e)
        SCHEDULER_WAKE.wait(wait)

# === ЮKASSA: READ-ONLY СВЕРКА (никаких автоматических списаний/возвратов) ===
reconcile_lock=threading.Lock()
reconcile_wakeup=threading.Event()

def provider_enabled(): return bool(YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY)

def yookassa_get(path,params=None):
    if not provider_enabled(): raise Busy('Ключи ЮKassa не настроены.')
    url='https://api.yookassa.ru/v3/'+path.lstrip('/')
    if params: url+='?'+urlencode(params)
    auth=base64.b64encode((YOOKASSA_SHOP_ID+':'+YOOKASSA_SECRET_KEY).encode()).decode()
    req=Request(url,headers={'Authorization':'Basic '+auth,'Accept':'application/json','User-Agent':'CalidoCoffee/2.0'},method='GET')
    # urllib follows redirects by default. Never forward a merchant credential to another host.
    from urllib.request import build_opener, HTTPRedirectHandler
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs): return None
    try:
        with build_opener(NoRedirect()).open(req,timeout=8) as response:
            raw=response.read(2*1024*1024+1)
    except HTTPError as exc:
        exc.calido_operation = ('payments_list' if path == 'payments' else
                                'refunds_list' if path == 'refunds' else 'payment_lookup')
        try: exc.close()
        except Exception: pass
        raise
    if len(raw)>2*1024*1024: raise ValueError('Provider response too large')
    data=json.loads(raw)
    if not isinstance(data,dict): raise ValueError('Invalid provider response')
    return data

def minor_amount(obj):
    if not isinstance(obj,dict): raise ValueError('Bad amount')
    v=Decimal(str(obj['value'])); amount=v*100
    if not v.is_finite() or amount!=amount.to_integral_value() or amount<0 or amount>10**14: raise ValueError('Bad amount')
    currency=obj['currency']
    if not isinstance(currency,str) or not re.fullmatch(r'[A-Z]{3}',currency): raise ValueError('Bad currency')
    return int(amount),currency

def parse_provider_time(value,default=None):
    if not isinstance(value,str): return default if default is not None else time.time()
    try: return datetime.fromisoformat(value.replace('Z','+00:00')).timestamp()
    except (ValueError,OverflowError): return default if default is not None else time.time()

def provider_id_valid(value): return isinstance(value,str) and bool(re.fullmatch(r'[A-Za-z0-9_-]{1,128}',value))

def apply_order_refund(cur,payment):
    if not payment or payment['status']!='accepted' or not payment['telegram_charge_id'] or not payment['order_key'] or payment['currency']!='RUB': return
    cur.execute("SELECT COALESCE(SUM(amount_minor),0) AS n FROM payment_refunds WHERE provider_charge_id=? AND currency=? AND status='succeeded'",(payment['provider_charge_id'],payment['currency']))
    amount=int(cur.fetchone()['n'])
    if amount<=0: return
    if amount>payment['amount_minor']:
        admin_notice(cur,'refund-excess:'+str(payment['id']),'⚠️ Сумма возвратов превышает подтверждённый платёж. Нужна ручная проверка.',payment['order_key']); return
    cur.execute('SELECT * FROM orders WHERE order_key=?',(payment['order_key'],)); o=cur.fetchone()
    if not o or o['paid_at'] is None or o['chat_id']!=payment['chat_id'] or payment['amount_minor']!=o['total_sum']*100: return
    if amount<=o['refund_minor']: return
    full=amount>=payment['amount_minor']; hold=full and o['customer_received_at'] is None and o['status'] in ('scheduled','cooking','ready') and o['refund_decision'] is None
    cur.execute('UPDATE orders SET refund_minor=?,refund_hold=(refund_hold OR ?) WHERE order_key=?',(amount,hold,o['order_key']))
    key=o['order_key']; label=f'Заказ №{o["order_no"]}'; amount_text=format_money(amount,'RUB')
    if hold:
        cur.execute("UPDATE notification_outbox SET terminal=1 WHERE order_key=? AND kind IN ('barista','reminder') AND delivered_at IS NULL AND lease_token IS NULL",(key,))
        admin_notice(cur,'refund-hold:'+key,f'⚠️ {label}: полный возврат {amount_text}. Подготовка приостановлена. /refund_decision {o["order_no"]} cancel или continue',key)
        enqueue(cur,'refund-hold-staff:'+key,order_staff_chat(o),'barista',order_test_prefix(o)+f'🛑 {label}: полный возврат. Прекратите приготовление до решения администратора.',key)
        enqueue(cur,'refund-hold-client:'+key,o['chat_id'],'client',f'{label}: полный возврат подтверждён. Уточните дальнейшие действия у администратора.',key)
    elif o['customer_received_at'] is None and not full:
        enqueue(cur,'partial-refund:'+key+':'+str(amount),order_staff_chat(o),'barista',order_test_prefix(o)+f'↩️ {label}: частичный возврат (всего {amount_text}). Состав заказа автоматически не изменён.',key)

def reconcile_payment(p):
    pid=p.get('id'); status=p.get('status')
    if not provider_id_valid(pid) or status not in ('pending','waiting_for_capture','succeeded','canceled'): return
    amount,currency=minor_amount(p['amount']); now=time.time()
    paid_at=parse_provider_time(p.get('captured_at') or p.get('created_at'),now)
    refunded=0
    if p.get('refunded_amount'):
        refunded,rc=minor_amount(p['refunded_amount'])
        if rc!=currency: refunded=0
    with db_conn() as conn,conn.cursor() as cur:
        cur.execute('SELECT * FROM payments WHERE provider_charge_id=?',(pid,)); existing=cur.fetchone()
        if existing:
            issue=existing['issue']; new_status=existing['status']
            if existing['amount_minor']!=amount or existing['currency']!=currency or (existing['telegram_charge_id'] and status!='succeeded'):
                issue='provider_status_or_amount_mismatch'; new_status='review'
                payment_problem(cur,existing['id'],existing['order_key'],issue,amount)
            # Never mark an order fulfilled/cancelled based on an unverified association.
            cur.execute('''UPDATE payments SET provider_status=?,refunded_minor=MAX(refunded_minor,?),checked_at=?,status=?,issue=? WHERE id=?''',
                        (status,refunded,now,new_status,issue,existing['id']))
            cur.execute('SELECT * FROM payments WHERE id=?',(existing['id'],)); apply_order_refund(cur,cur.fetchone())
        elif status=='succeeded':
            # This merchant can contain unrelated payments. No guessing by sum/time/description.
            cur.execute('''INSERT INTO payments(provider_charge_id,amount_minor,currency,paid_at,source,status,issue,provider_status,refunded_minor,checked_at)
                VALUES (?,?,?,?,'yookassa','unmatched','no_verified_order_link',?,?,?) RETURNING id''',(pid,amount,currency,paid_at,status,refunded,now))
            ident=cur.fetchone()['id']
            # Allow the Telegram event a short grace period before the unmatched warning.
            # The monitor only alerts when the row is still unmatched after that period.

def reconcile_refund(r):
    rid=r.get('id'); pid=r.get('payment_id'); status=r.get('status')
    if not provider_id_valid(rid) or not provider_id_valid(pid) or status not in ('pending','succeeded','canceled'): return
    amount,currency=minor_amount(r['amount']); when=parse_provider_time(r.get('created_at'))
    with db_conn() as conn,conn.cursor() as cur:
        cur.execute('''INSERT INTO payment_refunds(refund_id,provider_charge_id,amount_minor,currency,status,created_at)
            VALUES (?,?,?,?,?,?) ON CONFLICT(refund_id) DO UPDATE SET status=EXCLUDED.status
            WHERE payment_refunds.provider_charge_id=EXCLUDED.provider_charge_id AND payment_refunds.amount_minor=EXCLUDED.amount_minor
            AND payment_refunds.currency=EXCLUDED.currency AND (payment_refunds.status<>'succeeded' OR EXCLUDED.status='succeeded')
            RETURNING refund_id''',(rid,pid,amount,currency,status,when))
        if not cur.fetchone(): return
        if status=='succeeded':
            cur.execute('''UPDATE payments SET refunded_minor=MAX(refunded_minor,COALESCE((SELECT SUM(r.amount_minor) FROM payment_refunds r
                 WHERE r.provider_charge_id=payments.provider_charge_id AND r.currency=payments.currency AND r.status='succeeded'),0))
                 WHERE provider_charge_id=? AND currency=? RETURNING *''',(pid,currency))
            p=cur.fetchone()
            if p: apply_order_refund(cur,p); admin_notice(cur,'refund:'+rid,f'↩️ ЮKassa подтвердила возврат {amount/100:.2f} {currency}. Заказ {p["order_key"] or "не сопоставлен"}.',p['order_key'])

def scan_provider_collection(path,meta_key,handler):
    now=time.time()
    with db_conn() as conn,conn.cursor() as cur:
        cur.execute('SELECT value FROM calido_meta WHERE key=?',(meta_key,)); row=cur.fetchone()
        cur.execute("SELECT value FROM calido_meta WHERE key='v2_migrated'"); deployed=cur.fetchone()
    baseline=float(deployed['value']) if deployed else STARTED
    since=float(row['value']) if row else baseline-3600
    # Keep an overlap for delayed settlements. Ignore already-settled pre-migration payments with no known ID.
    since=max(0,min(since-86400,now-3600))
    params={'limit':100,'created_at.gte':datetime.fromtimestamp(since,timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'),
            'created_at.lte':datetime.fromtimestamp(now,timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')}
    cursor=None; visited=set()
    for _ in range(50):
        if cursor: params['cursor']=cursor
        data=yookassa_get(path,params)
        items=data.get('items')
        if not isinstance(items,list): raise ValueError('Provider list missing items')
        for p in items:
            if not isinstance(p,dict): continue
            if path=='payments' and p.get('status')=='succeeded':
                paid_ts=parse_provider_time(p.get('captured_at') or p.get('created_at'),now)
                if paid_ts<baseline-300:
                    # No verified mapping exists for old Telegram payments; avoid flagging every historic merchant sale.
                    continue
            handler(p)
        cursor=data.get('next_cursor')
        if not cursor: break
        if not isinstance(cursor,str) or cursor in visited: raise ValueError('Provider cursor invalid')
        visited.add(cursor)
    else: raise Busy('Provider pagination limit; checkpoint not advanced')
    with db_conn() as conn,conn.cursor() as cur:
        cur.execute('INSERT INTO calido_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value',(meta_key,str(now)))

def reconcile_once():
    if not provider_enabled(): heartbeat('reconcile_ok',False); return False
    if not reconcile_lock.acquire(False): return False
    try:
        scan_provider_collection('payments','reconcile_from',reconcile_payment)
        scan_provider_collection('refunds','refund_from',reconcile_refund)
        # Recheck known provider IDs directly, including older transactions that may have changed.
        with db_conn() as conn,conn.cursor() as cur:
            cur.execute('''SELECT provider_charge_id FROM payments WHERE provider_charge_id IS NOT NULL AND
               (checked_at IS NULL OR checked_at<?) AND (paid_at>? OR status IN ('review','unmatched'))
               ORDER BY checked_at NULLS FIRST LIMIT 10''',(time.time()-86400,time.time()-7*86400))
            ids=[r['provider_charge_id'] for r in cur.fetchall()]
        for pid in ids:
            if provider_id_valid(pid): reconcile_payment(yookassa_get('payments/'+pid))
        heartbeat('reconcile'); heartbeat('reconcile_ok',True); return True
    except Exception as e:
        heartbeat('reconcile_ok',False); report_error('yookassa_reconcile',e); return False
    finally: reconcile_lock.release()

def reconcile_loop():
    while True:
        reconcile_wakeup.clear()
        reconcile_once()
        reconcile_wakeup.wait(RECONCILE_INTERVAL)

# === МОНИТОРИНГ ===
def monitor_condition(cur,key,active,problem,recovery,now):
    cur.execute('INSERT INTO monitor_alerts(key,active,last_alert) VALUES (?,0,0) ON CONFLICT(key) DO NOTHING',(key,))
    cur.execute('SELECT active,last_alert FROM monitor_alerts WHERE key=?',(key,)); old=cur.fetchone()
    if active and (not old or not old['active'] or now-old['last_alert']>=SYSTEM_ALERT_INTERVAL):
        admin_notice(cur,f'monitor:{key}:{uuid.uuid4().hex}',problem)
        cur.execute('INSERT INTO monitor_alerts(key,active,last_alert) VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET active=1,last_alert=EXCLUDED.last_alert',(key,now))
    elif not active and old and old['active']:
        admin_notice(cur,f'recovered:{key}:{uuid.uuid4().hex}',recovery)
        cur.execute('UPDATE monitor_alerts SET active=0,last_alert=? WHERE key=?',(now,key))

# Direct, rate-limited fallback when PostgreSQL itself is unavailable.
last_db_alert=0.

def cleanup_due(now,last):
    t=saratov_now(now); cutoff=t.replace(hour=3,minute=0,second=0,microsecond=0)
    if t<cutoff: cutoff-=timedelta(days=1)
    return last!=cutoff.date().isoformat(),cutoff.date().isoformat()

def cleanup_batch(now):
    with db_conn() as conn,conn.cursor() as cur:
        due,day=cleanup_due(now,meta_read(cur,'cleanup_day'))
        if not due: return
        cur.execute("""SELECT n.id FROM notification_outbox n
          LEFT JOIN orders o ON o.order_key=n.order_key
          WHERE n.delivered_at<? AND n.body<>'' AND ((n.order_key IS NULL AND n.kind='admin' AND (n.group_key LIKE 'monitor:%' OR n.group_key LIKE 'recovered:%')) OR
             (n.kind IN ('client','barista','reminder') AND o.status='ready' AND o.ready_at<? AND NOT EXISTS
               (SELECT 1 FROM payments p WHERE p.order_key=o.order_key AND p.status IN ('review','unmatched') AND p.resolved_at IS NULL)))
          ORDER BY n.id LIMIT 100""",(now-30*86400,now-30*86400))
        chosen_ids=[r['id'] for r in cur.fetchall()]
        count=0
        if chosen_ids:
            ph=','.join('?'*len(chosen_ids))
            cur.execute(f"UPDATE notification_outbox SET body='', last_error=NULL WHERE id IN ({ph})",chosen_ids)
            count=cur.rowcount
        total=int(meta_read(cur,'cleanup_count','0'))+count
        meta_write(cur,'cleanup_count',total)
        # Minimize PII (152-FZ): strip customer name/username header from old completed orders (>30 days).
        cur.execute("""UPDATE orders SET text=COALESCE(structured_receipt,'')
          WHERE status='ready' AND ready_at<? AND text LIKE '👤 Клиент:%'
            AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.order_key=orders.order_key AND p.status IN ('review','unmatched') AND p.resolved_at IS NULL)""",(now-30*86400,))
        if count<100:
            meta_write(cur,'cleanup_day',day); meta_write(cur,'cleanup_last',saratov_now(now).strftime('%d.%m.%Y %H:%M')+f'; компактных записей: {total}')
            meta_write(cur,'cleanup_count','0')
        return count

def monitor_loop():
    global last_db_alert
    last_size=0.
    db_failed=False
    while True:
        now=time.time()
        try:
            with db_conn() as conn,conn.cursor() as cur:
                heartbeat('db',True)
                with state_lock: snapshot=dict(state)
                for name,max_age in [('poll',90),('scheduler',30),('outbox',90)]:
                    healthy = bool(snapshot[name]) and now-snapshot[name] <= max_age
                    # Startup grace suppresses alerts, not existing incident state.
                    if healthy or now-STARTED>120:
                        monitor_condition(cur,name,not healthy,f'🚨 Компонент {name} не отвечает.',f'✅ Компонент {name} восстановлен.',now)
                provider_healthy = (provider_enabled() and snapshot['reconcile_ok'] and
                                    bool(snapshot['reconcile']) and now-snapshot['reconcile']<=900)
                if provider_healthy or now-STARTED>420:
                    monitor_condition(cur,'yookassa',not provider_healthy,
                                      '⚠️ Сверка ЮKassa недоступна. Проверьте ключи и подключение. Нужна ручная сверка.', '✅ Сверка ЮKassa восстановлена.',now)
                cur.execute('''SELECT * FROM notification_outbox WHERE delivered_at IS NULL AND terminal=0 AND alert_sent=0
                    AND kind IN ('barista','reminder') AND created_at<? ORDER BY id LIMIT 20''',(now-120,))
                for row in cur.fetchall():
                    cur.execute('UPDATE notification_outbox SET alert_sent=1 WHERE id=?',(row['id'],))
                    admin_notice(cur,'delivery-delayed:'+row['group_key'],f"🚨 Уведомление бариста задержано более 2 минут. Заказ {row['order_key']}. Попыток: {row['attempts']}. Заказ сохранён.",row['order_key'])
                cur.execute("SELECT id,order_key,amount_minor,provider_charge_id FROM payments WHERE status='unmatched' AND paid_at<? AND resolved_at IS NULL ORDER BY id LIMIT 100",(now-120,))
                for p in cur.fetchall(): payment_problem(cur,p['id'],p['order_key'],'ЮKassa: платёж без подтверждённой привязки; ID '+p['provider_charge_id'],p['amount_minor'])
                cur.execute("SELECT order_key,order_no FROM orders WHERE status='payment_processing' AND processing_at<? ORDER BY processing_at LIMIT 50",(now-900,))
                for o in cur.fetchall(): admin_notice(cur,'processing-stuck:'+o['order_key'],f'⚠️ Заказ №{o["order_no"]}: платёж обрабатывается более 15 минут. Проверьте ЮKassa. Не освобождайте до проверки. Ключ: {o["order_key"]}.',o['order_key'])
                # Stale/unknown legacy rows are kept until verified, instead of deleting a possible paid order.
                cur.execute("SELECT count(*) AS n FROM orders WHERE status='payment_review' AND issue='legacy_unverified'"); n=cur.fetchone()['n']
                if n: admin_notice(cur,'legacy-review',f'⚠️ Старые счета до миграции: {n} требуют проверки. Команда /payment_issues.')
                with err_lock: batch=list(errors); errors.clear()
                if batch: cur.executemany('INSERT INTO technical_errors(created_at,area,kind) VALUES (?,?,?)',batch)
                cur.execute('DELETE FROM technical_errors WHERE created_at<?',(now-7*86400,))
                cur.execute('DELETE FROM technical_errors WHERE id IN (SELECT id FROM technical_errors ORDER BY id DESC LIMIT -1 OFFSET 1000)')
            if now-last_size>=3600 or DISK_FAULT.is_set():
                with db_conn() as conn,conn.cursor() as cur:
                    with _disk_fault_lock:
                        new_fault = DISK_FAULT.is_set() and _last_disk_fault_ts > float(meta_read(cur, 'storage_fault_at', '0') or '0')
                    if now-last_size>=3600 or meta_read(cur,'storage_block','0')!='1' or new_fault: storage_monitor(cur,now)
                if now-last_size>=3600: last_size=now
            try_storage_auto_recovery(now)
            # Bound maintenance: one batch per monitor cycle; no long transaction.
            for _ in range(5):
                if cleanup_batch(now)!=100: break
                time.sleep(1)
            if db_failed:
                db_failed=False
                with db_conn() as conn,conn.cursor() as cur: admin_notice(cur,'db-restored:'+str(int(now//60)),'✅ Соединение с базой данных SQLite восстановлено.')
        except Exception as e:
            heartbeat('db',False); report_error('monitor',e); db_failed=True
            if ADMIN_ID and now-last_db_alert>=SYSTEM_ALERT_INTERVAL:
                last_db_alert=now
                try: bot.send_message(ADMIN_ID,'🚨 База данных SQLite или внутренняя диагностика недоступны. Новые платежи могут быть заблокированы. Проверьте Bothost.')
                except Exception: pass
        time.sleep(60)

def status_snapshot():
    with state_lock: return dict(state)

@app.route('/health',methods=['GET'])
def health_api(): return jsonify(ok=True)

@app.route('/ready',methods=['GET'])
def ready_api():
    now=time.time(); s=status_snapshot()
    try:
        with db_conn(http=True, readonly=True) as conn, conn.cursor() as cur:
            cur.execute('SELECT 1')
        db=True
    except Exception: db=False
    ok=db and bool(PAYMENT_TOKEN and orders_chat()) and all(now-s[k]<max_age for k,max_age in [('poll',90),('scheduler',30),('outbox',90)])
    return jsonify(ok=bool(ok)),200 if ok else 503

# === TELEGRAM: ПРАВА И КОМАНДЫ ===
def is_admin(uid,chat): return ADMIN_ID>0 and uid==ADMIN_ID and chat==ADMIN_ID

def denied_action(uid,action):
    if not take_rate(('denied_uid',uid),2) or not take_rate(('denied_global',),20): return
    try:
        with db_conn() as conn,conn.cursor() as cur: audit(cur,uid,'denied_'+action)
    except Exception as e: report_error('denied_audit',e)

def can_ready(uid,chat): return is_admin(uid,chat) or (BARISTA_CHAT_ID!=0 and chat==BARISTA_CHAT_ID and (uid==ADMIN_ID or uid in BARISTA_USER_IDS))


PAYMENT_STATUS_LABELS = {'accepted':'Принято', 'review':'Требует проверки', 'unmatched':'Не сопоставлено'}
ORDER_STATUS_LABELS = {'payment_processing':'Платёж обрабатывается', 'payment_review':'Платёж на проверке'}


def format_money(minor, currency):
    value = Decimal(minor) / 100
    return f'{value:.2f} {"₽" if currency == "RUB" else currency}'


def format_payments_report(rows):
    lines = ['Онлайн-платежи за сегодня (Саратов):']
    if not rows: return lines[0] + '\nНет платежей.'
    accepted = {}
    for r in rows:
        currency = r['currency']
        label = PAYMENT_STATUS_LABELS.get(r['status'], 'Неизвестный статус')
        lines.append(f'{label}: {r["n"]} • {format_money(r["s"], currency)}, возвраты {format_money(r["refunds"], currency)}')
        if r['status'] == 'accepted':
            accepted[currency] = accepted.get(currency, 0) + r['s'] - r['refunds']
    if accepted:
        lines.append('\nПринято за вычетом учтённых возвратов (до комиссий):')
        for currency, amount in sorted(accepted.items()): lines.append(format_money(amount, currency))
    else:
        lines.append('\nПодтверждённых принятых платежей нет.')
    lines.append('Возвраты относятся к платежам, принятым сегодня; это не банковская выписка и не чистая прибыль.')
    return '\n'.join(lines)


MONITOR_LABELS = {'poll':'Telegram polling', 'scheduler':'Планировщик', 'outbox':'Очередь уведомлений', 'yookassa':'ЮKassa', 'db_size':'Размер базы'}


def current_technical_issues(snapshot, now, active_keys, financial_count, delayed_count, stuck_count=0, storage_blocked=None):
    issues = []
    for name, max_age in [('poll',90), ('scheduler',30), ('outbox',90)]:
        if not snapshot[name] or now - snapshot[name] >= max_age:
            issues.append(MONITOR_LABELS[name] + ': нет свежего сигнала' if now - STARTED > 120 else MONITOR_LABELS[name] + ': ожидается подтверждение запуска')
    if not provider_enabled(): issues.append('ЮKassa: API не настроен')
    elif not snapshot['reconcile_ok'] or not snapshot['reconcile'] or now - snapshot['reconcile'] > 900:
        issues.append('ЮKassa: нет актуальной успешной сверки')
    if snapshot.get('menu_sync_ok') is False: issues.append('Кнопка меню Telegram: синхронизация не подтверждена')
    if (snapshot['db_size'] >= 400*1024*1024 if snapshot['db_size'] is not None else 'db_size' in active_keys): issues.append('Размер базы: превышен порог мониторинга')
    is_blocked = ('storage_block' in active_keys or DISK_FAULT.is_set()) if storage_blocked is None else bool(storage_blocked)
    if is_blocked: issues.append('Защита хранилища: приём новых заказов заблокирован (/storage)')
    if financial_count: issues.append(f'Финансовые операции на проверке: {financial_count} (/payment_issues)')
    if stuck_count: issues.append(f'Заказы с неопределённым или задержанным платежом: {stuck_count} (/payment_issues)')
    if delayed_count: issues.append(f'Просроченные уведомления бариста: {delayed_count} (/queue)')
    return issues


def format_errors_report(issues, rows):
    active = '\n'.join('• '+x for x in issues) or 'По текущим проверкам проблем не обнаружено.'
    history = '\n'.join(f'{saratov_now(r["created_at"]).strftime("%d.%m %H:%M")} {r["area"]}: {r["kind"]}' for r in rows) or 'Нет.'
    return 'Текущие проблемы и проверки:\n'+active+'\n\nИстория технических ошибок (до 25 последних, за 7 дней):\n'+history


def send_text(chat,text,markup=None):
    for n,chunk in enumerate(split_message(text)):
        bot.send_message(chat,chunk,reply_markup=markup if n==0 else None)

def stop_main_markup():
    m=InlineKeyboardMarkup(row_width=2)
    m.add(*[InlineKeyboardButton(label,callback_data='sl_cat_'+key) for key,label in CATEGORY_LABELS.items()])
    m.add(InlineKeyboardButton('📋 Что сейчас в стопе',callback_data='sl_show'))
    m.add(InlineKeyboardButton('🗑 Очистить весь стоп-лист',callback_data='sl_clear'))
    return m

def stop_cat_markup(cat,stopped):
    m=InlineKeyboardMarkup(row_width=1)
    for pid,p in MENU_CATALOG.items():
        if p['category']==cat: m.add(InlineKeyboardButton(('🔴 ' if pid in stopped else '🟢 ')+p['title'],callback_data=f'sl_tog_{cat}_{pid}'))
    m.add(InlineKeyboardButton('⬅️ Назад к категориям',callback_data='sl_main')); return m

def callback_reply(call,text=''):
    try: bot.answer_callback_query(call.id,text=text[:190] or None)
    except Exception as e: report_error('callback_answer',e)

def stop_set_item(cur,uid,pid,desired=None):
    if desired is None:
        cur.execute('SELECT 1 FROM stop_list WHERE prod_id=?',(pid,)); desired=not bool(cur.fetchone())
    if desired:
        cur.execute('INSERT INTO stop_list(prod_id) VALUES (?) ON CONFLICT DO NOTHING',(pid,))
        if cur.rowcount: audit(cur,uid,'stoplist_add',pid)
        return '🔴 Убрано в стоп'
    cur.execute('DELETE FROM stop_list WHERE prod_id=?',(pid,))
    if cur.rowcount: audit(cur,uid,'stoplist_remove',pid)
    return '🟢 Снова в меню'

def stop_callback(call):
    uid=call.from_user.id; chat=call.message.chat.id
    if not is_admin(uid,chat): denied_action(uid,'stoplist'); callback_reply(call,'Нет доступа.'); return
    data=call.data; msg=''; action=None
    with db_conn() as conn,conn.cursor() as cur:
        if data.startswith('sl_tog_') or data=='sl_clear_confirm':
            if data=='sl_clear_confirm': cur.execute('DELETE FROM stop_list'); audit(cur,uid,'stoplist_clear'); action='clear'; msg='Стоп-лист очищен.'
            else:
                rest=data[len('sl_tog_'):]; cat,sep,pid=rest.partition('_')
                if not sep or cat not in CATEGORY_LABELS or pid not in MENU_CATALOG or MENU_CATALOG[pid]['category']!=cat: raise BadRequest('Товар не найден.')
                msg=stop_set_item(cur,uid,pid)
                action=cat
        stopped=strict_stoplist(cur)
    if action: invalidate_stoplist()
    if data=='sl_clear':
        markup=InlineKeyboardMarkup(); markup.add(InlineKeyboardButton('Подтвердить очистку',callback_data='sl_clear_confirm')); markup.add(InlineKeyboardButton('Отмена',callback_data='sl_main'))
        text='Очистить весь стоп-лист?'
    elif data=='sl_show':
        text='🛑 Сейчас в стоп-листе:\n\n'+'\n'.join('🔴 '+MENU_CATALOG[p]['title'] for p in sorted(stopped) if p in MENU_CATALOG) if stopped else '✅ Стоп-лист пуст — все позиции доступны в меню.'
        markup=InlineKeyboardMarkup(); markup.add(InlineKeyboardButton('⬅️ Назад к категориям',callback_data='sl_main'))
    elif data.startswith('sl_cat_') or (action and action!='clear'):
        cat=action if action and action!='clear' else data[len('sl_cat_'):]
        if cat not in CATEGORY_LABELS: callback_reply(call,'Категория не найдена.'); return
        text=CATEGORY_LABELS[cat]+'\nНажмите на позицию, чтобы убрать в стоп (🔴) или вернуть в меню (🟢):'; markup=stop_cat_markup(cat,stopped)
    else:
        text=f'🛑 Управление стоп-листом\nСейчас в стопе позиций: {len(stopped)}\n\nВыберите категорию:'; markup=stop_main_markup()
    callback_reply(call,msg)
    try: bot.edit_message_text(text,chat,call.message.message_id,reply_markup=markup)
    except Exception as e:
        if getattr(e,'error_code',None)!=400: report_error('stoplist_edit',e)

def mark_staff_ready(uid,*,key=None,number=None,allow_test=False):
    """One atomic readiness transition for both the button and the fallback command."""
    if (key is None)==(number is None): raise ValueError('Specify exactly one order identifier')
    now=time.time()
    with db_conn() as conn,conn.cursor() as cur:
        if key is not None:
            cur.execute("UPDATE orders SET status='ready',ready_at=?,updated_at=? WHERE order_key=? AND status='cooking' AND paid_at IS NOT NULL AND refund_hold=0 AND COALESCE(refund_decision,'')<>'cancel' AND (NOT test_order OR ?) RETURNING order_key,chat_id,order_no",(now,now,key,allow_test and uid==ADMIN_ID))
        else:
            cur.execute("UPDATE orders SET status='ready',ready_at=?,updated_at=? WHERE order_no=? AND status='cooking' AND paid_at IS NOT NULL AND refund_hold=0 AND COALESCE(refund_decision,'')<>'cancel' AND (NOT test_order OR ?) RETURNING order_key,chat_id,order_no",(now,now,number,allow_test and uid==ADMIN_ID))
        o=cur.fetchone()
        if o:
            key=o['order_key']
            order_event(cur,key,'cooking','ready',uid,'staff_ready'); audit(cur,uid,'order_ready',key)
            enqueue(cur,'client-ready:'+key,o['chat_id'],'client',f'Мы уже все приготовили! Ждем Вас🫶🏻\nЗаказ №{o["order_no"]}',key)
            # Prevent unsent duplicate preparation notifications after this action, if a retry is still queued.
            cur.execute("UPDATE notification_outbox SET terminal=1 WHERE order_key=? AND kind IN ('barista','reminder') AND delivered_at IS NULL AND lease_token IS NULL",(key,))
    return o


def ready_callback(call):
    uid=call.from_user.id; chat=call.message.chat.id
    if not can_ready(uid,chat): denied_action(uid,'ready'); callback_reply(call,'Нет доступа.'); return
    key=call.data[len('ready_'):]
    o=mark_staff_ready(uid,key=key,allow_test=is_admin(uid,chat))
    if not o:
        callback_reply(call,'Заказ уже готов или не найден.')
        try: bot.edit_message_reply_markup(chat,call.message.message_id,reply_markup=None)
        except Exception: pass
        return
    callback_reply(call,'Готовность сохранена. Уведомление гостю в очереди.')
    try:
        original=call.message.text or ''
        bot.edit_message_text(original[:3500]+'\n\n✅ Статус: Заказ готов',chat,call.message.message_id,reply_markup=None)
    except Exception as e:
        report_error('ready_edit',e)
        try: bot.edit_message_reply_markup(chat,call.message.message_id,reply_markup=None)
        except Exception: pass

ACTIVE_ORDERS_PAGE_SIZE=5


def active_order_staff_text(o):
    scheduled=o['status']=='scheduled'
    status='📅 Предзаказ: пока не готовить' if scheduled else '⏳ В приготовлении'
    if o.get('refund_hold'): status='🛑 Полный возврат: ожидание решения'
    elif o.get('target_at') and time.time()>o['target_at']+300: status+=' · ⚠️ задержка'
    target=o.get('target_at')
    target_label=saratov_now(target).strftime('%d.%m %H:%M') if target else (o.get('ready_label') or o.get('target_hhmm') or 'не указано')
    text=f'Заказ №{o["order_no"]} • {status}\nОплачено: {o["total_sum"]} ₽ • {saratov_now(o["paid_at"]).strftime("%d.%m %H:%M")}\nГотовность: {target_label}'
    if scheduled and o.get('remind_at'):
        text+='\nНачать приготовление: '+saratov_now(o['remind_at']).strftime('%d.%m %H:%M')
    if o.get('customer_received_at') is not None:
        text+='\n✓ Клиент подтвердил получение: '+saratov_now(o['customer_received_at']).strftime('%d.%m %H:%M')+' (статус бариста не изменён)'
    return order_test_prefix(o)+text+'\n\n'+order_text(o)


def staff_order_command(message,cmd,args):
    uid=message.from_user.id; chat=message.chat.id
    if not can_ready(uid,chat):
        denied_action(uid,cmd); return
    if cmd=='ready':
        raw=args.strip().lstrip('№').strip()
        if not re.fullmatch(r'[0-9]{1,19}',raw) or not 1<=int(raw)<=9223372036854775807:
            send_text(chat,'Использование: /ready НОМЕР (например, /ready 6).'); return
        number=int(raw); o=mark_staff_ready(uid,number=number,allow_test=is_admin(uid,chat))
        if not o:
            send_text(chat,f'Заказ №{number} не найден или не находится в статусе приготовления.'); return
        send_text(chat,f'✅ Заказ №{number} готов. Уведомление гостю в очереди.'); return
    if cmd!='active_orders': return
    if args and (not re.fullmatch(r'[0-9]{1,5}',args) or not 1<=int(args)<=10000):
        send_text(chat,'Использование: /active_orders или /active_orders НОМЕР_СТРАНИЦЫ'); return
    page=int(args or '1'); size=ACTIVE_ORDERS_PAGE_SIZE
    with db_conn() as conn,conn.cursor() as cur:
        cur.execute("SELECT * FROM orders WHERE (status IN ('scheduled','cooking') OR refund_hold) AND paid_at IS NOT NULL AND COALESCE(refund_decision,'')<>'cancel' AND (NOT test_order OR ?) ORDER BY CASE status WHEN 'cooking' THEN 0 ELSE 1 END,COALESCE(target_at,paid_at),order_no LIMIT ? OFFSET ?",(is_admin(uid,chat),size+1,(page-1)*size))
        rows=cur.fetchall()
    if not rows:
        send_text(chat,'Незавершённых оплаченных заказов нет.' if page==1 else 'На этой странице заказов нет. /active_orders — первая страница.'); return
    more=len(rows)>size
    send_text(chat,f'📋 Активные заказы • страница {page}\nВосстановленные карточки, не новые заказы. Сверяйте номер заказа.')
    for o in rows[:size]:
        parts=split_message(active_order_staff_text(o))
        for i,part in enumerate(parts):
            if len(parts)>1: part=f'Заказ №{o["order_no"]} • Часть {i+1}/{len(parts)}\n'+part
            send_text(chat,part,ready_markup(o['order_key']) if o['status']=='cooking' and not o.get('refund_hold') and i==len(parts)-1 else None)
    if more: send_text(chat,f'Следующая страница: /active_orders {page+1}')


ADMIN_HELP='''☕️ Calido Coffee — команды администратора
/admin — кнопочная панель управления
/stoplist — стоп-лист
/active_orders — восстановить карточки незавершённых заказов
/ready НОМЕР — отметить оплаченный заказ готовым
/health — диагностика
/storage — хранилище; /storage volume ИСПОЛЬЗОВАНО_МБ ВСЕГО_МБ; /storage resume ПОДТВЕРЖДАЮ
/queue — очередь уведомлений
/payments today|yesterday|week|month|ГГГГ-ММ-ДД — отчёт
/load — загрузка бара и кухни
/service — временная остановка
/test — тестовые заказы администратора
/refund_decision НОМЕР continue|cancel — решение после полного возврата
/payment_issues — аномалии и зависшие платежи
/reconcile — запустить сверку ЮKassa
/errors — текущие проблемы и история ошибок
/myid — личный ID и ID чата
/revoke_sessions ID — отозвать сессии клиента
/release_payment КЛЮЧ — освободить заказ ТОЛЬКО после проверки, что платёж не состоялся
/resolve_payment ID — отметить финансовую аномалию проверенной вручную
/help — эта справка'''

def operations_command(message,cmd,args,respond=None):
    respond=respond or send_text
    uid=message.from_user.id; chat=message.chat.id; admin=is_admin(uid,chat)
    if not can_ready(uid,chat) or (cmd in ('test','refund_decision') and not admin): denied_action(uid,cmd); return
    now=time.time(); bits=args.lower().split(); text=''
    with db_conn() as conn,conn.cursor() as cur:
        if cmd=='refund_decision':
            if len(bits)!=2 or not re.fullmatch(r'[0-9]{1,18}',bits[0]) or bits[1] not in ('continue','cancel'): text='Использование: /refund_decision НОМЕР continue|cancel'
            else:
                cur.execute('SELECT * FROM orders WHERE order_no=?',(int(bits[0]),)); o=cur.fetchone()
                if not o or not o['refund_hold']: text='Нет заказа, ожидающего решения о полном возврате.'
                else:
                    decision=bits[1]; key=o['order_key']; cur.execute('UPDATE orders SET refund_hold=0,refund_decision=? WHERE order_key=?',(decision,key)); audit(cur,uid,'refund_'+decision,key)
                    text=f'Заказ №{o["order_no"]}: '+('разрешено выдать без повторной оплаты' if decision=='continue' else 'приготовление отменено')
                    enqueue(cur,'refund-decision:'+key,order_staff_chat(o),'barista',order_test_prefix(o)+text,key,decision=='continue' and o['status']=='cooking'); enqueue(cur,'refund-decision-client:'+key,o['chat_id'],'client',text,key)
        else:
            state=ops_state(cur,now)
            if not bits:
                visible=state if admin else public_ops(state)
                lines=['Настройки кофейни:']
                for g in ('bar','kitchen'):
                    l=visible['load'].get(g); v=visible['service'].get(g)
                    lines.append(f'{g}: '+(f'+{l["extra"]} мин до {saratov_now(l["until"]).strftime("%H:%M")}' if l else 'обычная загрузка')+'; '+('приём приостановлен' if v else 'приём включён по графику'))
                if admin: lines.append('Тестовый режим: '+('включён' if state['test_until'] else 'выключен'))
                text='\n'.join(lines)+'\n/load bar|kitchen|both 0|5|10|20 30|60|120\n/service bar|kitchen|both 30|60|120|day|off'+('\n/test 30|60|120|manual|off' if admin else '')
            elif cmd=='test' and len(bits)==1 and bits[0] in ('30','60','120','manual','off'):
                state['test_until']=0 if bits[0]=='off' else 4102444800 if bits[0]=='manual' else now+int(bits[0])*60; meta_write(cur,'operations_v220',canonical_json(state)); audit(cur,uid,'test',args); text='Тестовый режим '+('выключен.' if bits[0]=='off' else 'включён для новых заказов администратора. Оплата реальная, уведомления только в личный чат.')
            elif cmd in ('load','service') and bits[0] in ('bar','kitchen','both'):
                groups=('bar','kitchen') if bits[0]=='both' else (bits[0],)
                if cmd=='load' and ((len(bits)==2 and bits[1]=='0') or (len(bits)==3 and bits[1] in ('0','5','10','20') and bits[2] in ('30','60','120'))):
                    for g in groups:
                        if bits[1]=='0': state['load'].pop(g,None)
                        else: state['load'][g]={'extra':int(bits[1]),'until':now+int(bits[2])*60}
                    meta_write(cur,'operations_v220',canonical_json(state)); audit(cur,uid,'load',args); text='Загрузка обновлена. Уже оплаченные заказы не изменены.'
                elif cmd=='service' and len(bits)==2 and bits[1] in ('30','60','120','day','off','manual'):
                    if bits[1]=='manual' and not admin: text='Бессрочная остановка доступна только администратору.'
                    elif not admin and any(state['service'].get(g,{}).get('manual') for g in groups): text='Администратор установил бессрочную остановку; изменить её может только он.'
                    else:
                        for g in groups:
                            if bits[1]=='off': state['service'].pop(g,None); continue
                            until=4102444800 if bits[1]=='manual' else (saratov_now(now).replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)).timestamp() if bits[1]=='day' else now+int(bits[1])*60
                            state['service'][g]={'until':until,'manual':bits[1]=='manual'}
                        meta_write(cur,'operations_v220',canonical_json(state)); audit(cur,uid,'service',args); text='Приём заказов обновлён. Оплаченные заказы не изменены; график и стоп-лист продолжают действовать.'
                else: text='Неверные параметры. /load или /service без параметров — справка.'
            else: text='Неверные параметры. Отправьте команду без параметров для справки.'
    respond(chat,text)

def report_period(args,now):
    today=saratov_now(now).replace(hour=0,minute=0,second=0,microsecond=0)
    arg=args.strip().lower() or 'today'
    if arg in ('today','сегодня'): start,end=today,today+timedelta(days=1)
    elif arg in ('yesterday','вчера'): start,end=today-timedelta(days=1),today
    elif arg in ('week','неделя'): start,end=today-timedelta(days=6),today+timedelta(days=1)
    elif arg in ('month','месяц'): start,end=today.replace(day=1),today+timedelta(days=1)
    else:
        try: start=datetime.strptime(arg,'%Y-%m-%d').replace(tzinfo=SARATOV_TZ); end=start+timedelta(days=1)
        except ValueError: return None
    return start,end

def period_payments(cur,args,now):
    period=report_period(args,now)
    if not period: return '/payments today|yesterday|week|month|ГГГГ-ММ-ДД'
    start,end=period; lo,hi=start.timestamp(),end.timestamp()
    cur.execute("""SELECT p.currency,p.status,COALESCE(o.test_order,0) AS test,count(*) AS n,sum(p.amount_minor) AS amount
        FROM payments p LEFT JOIN orders o ON p.order_key=o.order_key WHERE p.paid_at>=? AND p.paid_at<? GROUP BY 1,2,3""",(lo,hi)); paid=cur.fetchall()
    cur.execute("""WITH settled AS (SELECT r.*,SUM(r.amount_minor) OVER(PARTITION BY r.provider_charge_id,r.currency ORDER BY r.created_at,r.refund_id) AS cumulative FROM payment_refunds r WHERE r.status='succeeded')
        SELECT r.currency,COALESCE(o.test_order,0) AS test,COALESCE(p.status='accepted' AND p.currency=r.currency,0) AS accepted,count(*) AS n,sum(r.amount_minor) AS amount,
        count(*) FILTER(WHERE p.amount_minor<=r.cumulative AND p.amount_minor>r.cumulative-r.amount_minor) AS full_n
        FROM settled r LEFT JOIN payments p ON p.provider_charge_id=r.provider_charge_id LEFT JOIN orders o ON o.order_key=p.order_key
        WHERE r.created_at>=? AND r.created_at<? GROUP BY 1,2,3""",(lo,hi)); refunds=cur.fetchall()
    lines=[f'Онлайн-операции: {start.strftime("%d.%m.%Y")} – {(end-timedelta(days=1)).strftime("%d.%m.%Y")} (Саратов)']; net={}
    for r in paid:
        label=PAYMENT_STATUS_LABELS.get(r['status'],r['status']); test='тест' if r['test'] else 'обычные / не сопоставленные'; lines.append(f'{label} ({test}): {r["n"]} · {format_money(r["amount"],r["currency"])}')
        if r['status']=='accepted':
            net[r['currency']]=net.get(r['currency'],0)+r['amount']; lines.append('Средний принятый платёж: '+format_money(Decimal(r['amount'])/r['n'],r['currency']))
    for r in refunds:
        lines.append(f'Возвраты ({"тест" if r["test"] else "обычные" if r["accepted"] else "не сопоставленные"}): {r["n"]} · {format_money(r["amount"],r["currency"])}; завершили полный возврат: {r["full_n"]}')
        if r['accepted']: net[r['currency']]=net.get(r['currency'],0)-r['amount']
    if not paid and not refunds: lines.append('Операций нет.')
    for currency,total in sorted(net.items()): lines.append('Принятые платежи минус зарегистрированные возвраты (до комиссий): '+format_money(total,currency))
    lines.append('Возвраты отнесены к дате создания операции ЮKassa, если дата завершения недоступна. Тесты включены в итог. Не банковская выписка и не прибыль.')
    return '\n'.join(lines)

def admin_command(message,cmd,args,respond=None):
    respond=respond or send_text
    uid=message.from_user.id; chat=message.chat.id
    if not is_admin(uid,chat):
        if cmd in ('stoplist','health','queue','payments','payment_issues','reconcile','errors','revoke_sessions','release_payment','resolve_payment','storage'): denied_action(uid,cmd)
        return
    now=time.time()
    if cmd=='help': respond(chat,ADMIN_HELP); return
    if cmd=='reconcile':
        if not provider_enabled(): respond(chat,'ЮKassa API не настроен. Используйте ручную сверку в личном кабинете.'); return
        with db_conn() as conn,conn.cursor() as cur: audit(cur,uid,'reconcile')
        reconcile_wakeup.set(); respond(chat,'Сверка запрошена. Результат можно посмотреть в /health и /payment_issues.'); return
    markup=None
    with db_conn() as conn,conn.cursor() as cur:
        if cmd=='stoplist':
            stopped=strict_stoplist(cur); text=f'🛑 Управление стоп-листом\nСейчас в стопе позиций: {len(stopped)}\n\nВыберите категорию:'; markup=stop_main_markup()
        elif cmd=='storage':
            bits=args.split()
            if not bits: text=storage_report(cur,True)
            elif len(bits)==3 and bits[0]=='volume':
                try:
                    used,total=(int(Decimal(x)*1000000) for x in bits[1:]); assert 0<=used<=total<=10**12 and total>0
                except (ValueError,InvalidOperation,OverflowError,AssertionError): text='Использование: /storage volume 64 500 (МБ)'
                else:
                    meta_write(cur,'storage_volume',json.dumps(dict(used=used,total=total,at=now)))
                    if used*100>=95*total:
                        meta_write(cur,'storage_block','1')
                        meta_write(cur,'storage_block_source','manual_volume')
                    audit(cur,uid,'storage_volume',f'{used}/{total}'); storage_monitor(cur,now); text=storage_report(cur,True)
            elif bits==['resume','ПОДТВЕРЖДАЮ']:
                sample=storage_sample(cur)
                disk=disk_volume_stats()
                has_fresh_sample = sample is not None and now-sample['at']<=STORAGE_FRESH
                ok_sample = has_fresh_sample and sample['used']*100<85*sample['total']
                ok_disk = (not has_fresh_sample) and disk is not None and disk['used']*100<85*disk['total']
                if not (ok_sample or ok_disk): text='Нужен свежий фактический замер тома ниже 85%. /storage volume ИСПОЛЬЗОВАНО ВСЕГО'
                else:
                    clear_disk_fault()
                    meta_write(cur,'storage_block','0')
                    meta_write(cur,'storage_block_source','')
                    meta_write(cur,'storage_auto_resumes','[]')
                    cur.execute("UPDATE monitor_alerts SET active=0,last_alert=? WHERE key='storage_block'",(now,))
                    audit(cur,uid,'storage_resume'); text='Блокировка снята после подтверждения. Другие ограничения сохраняются.'
            else: text='Использование: /storage, /storage volume ИСПОЛЬЗОВАНО ВСЕГО, /storage resume ПОДТВЕРЖДАЮ'
        elif cmd=='health':
            s=status_snapshot(); size=db_file_size()
            cur.execute('SELECT count(*) AS n FROM notification_outbox WHERE delivered_at IS NULL AND terminal=0'); q=cur.fetchone()['n']
            cur.execute("SELECT count(*) AS n FROM payments WHERE status IN ('review','unmatched') AND resolved_at IS NULL"); issues=cur.fetchone()['n']
            mem='н/д'
            try:
                with open('/proc/self/status',encoding='utf-8') as f:
                    match=re.search(r'^VmRSS:\s+(\d+)\s+kB',f.read(),re.M)
                    if match: mem=f'{int(match.group(1))/1024:.1f} МБ'
            except OSError: pass
            text=(f'☕️ Calido Coffee — диагностика\nSQLite: доступна ({DB_PATH})\nTelegram polling: {"работает" if now-s["poll"]<90 else "нет свежего сигнала"}\n'
                f'Право polling: {"получено" if s["poll_leader"] else "ожидание"}\n'
                f'Кнопка меню: {"синхронизирована" if s["menu_sync_ok"] is True else "не подтверждена"} (v={MINI_APP_VERSION})\n'
                f'Планировщик: {"работает" if now-s["scheduler"]<30 else "нет сигнала"}\nОчередь: {q}\n'
                f'ЮKassa: {"OK" if provider_enabled() and s["reconcile_ok"] and now-s["reconcile"]<=900 else "не проверена / ошибка / ручной режим"}\nПроблемные платежи: {issues}\n'
                f'База: {size/1024/1024:.2f} МБ\nRAM процесса: {mem}\nСоединение: SQLite WAL\n'
                f'Время работы: {int((now-STARTED)/60)} мин.\nПриём новых заказов: {"включён" if accepting_orders(cur) else "приостановлен"}')
            text+='\n\n'+storage_report(cur)
        elif cmd=='queue':
            cur.execute('''SELECT kind,count(*) AS n,min(created_at) AS oldest FROM notification_outbox WHERE delivered_at IS NULL AND terminal=0 GROUP BY kind ORDER BY kind'''); rows=cur.fetchall()
            text='Очередь уведомлений:\n'+('\n'.join(f'{r["kind"]}: {r["n"]} (старейшее {int((now-r["oldest"])/60)} мин.)' for r in rows) or 'Пусто.')
        elif cmd=='payments':
            text=period_payments(cur,args,now)
        elif cmd=='payment_issues':
            cur.execute("SELECT id,order_key,provider_charge_id,amount_minor,currency,issue FROM payments WHERE status IN ('review','unmatched') AND resolved_at IS NULL ORDER BY paid_at DESC LIMIT 20"); rows=cur.fetchall()
            text='Платежи на проверке (последние 20):\n'+('\n'.join(f'#{r["id"]} | {r["amount_minor"]/100:.2f} {r["currency"]} | {r["issue"]}\nЗаказ: {r["order_key"] or "—"}\nЮKassa: {r["provider_charge_id"] or "—"}' for r in rows) or 'Нет.')
            cur.execute("SELECT order_key,order_no,status,issue FROM orders WHERE status IN ('payment_processing','payment_review') ORDER BY created_at DESC LIMIT 20")
            text+='\n\nЗаказы с неопределённым состоянием:\n'+('\n'.join(f'№{r["order_no"]} • {ORDER_STATUS_LABELS.get(r["status"], "Неизвестный статус")} • {r["issue"] or ""}\n{r["order_key"]}' for r in cur.fetchall()) or 'Нет.')
        elif cmd=='errors':
            cur.execute('SELECT key FROM monitor_alerts WHERE active=1'); active_keys={r['key'] for r in cur.fetchall()}
            cur.execute("SELECT count(*) AS n FROM payments WHERE status IN ('review','unmatched') AND resolved_at IS NULL"); financial=cur.fetchone()['n']
            cur.execute("SELECT count(*) AS n FROM notification_outbox WHERE delivered_at IS NULL AND terminal=0 AND kind IN ('barista','reminder') AND created_at<?",(now-120,)); delayed=cur.fetchone()['n']
            cur.execute('SELECT * FROM technical_errors WHERE created_at>=? ORDER BY id DESC LIMIT 25',(now-7*86400,)); rows=cur.fetchall()
            cur.execute("SELECT count(*) AS n FROM orders WHERE status='payment_review' OR (status='payment_processing' AND processing_at<?)",(now-900,)); stuck=cur.fetchone()['n']
            text=format_errors_report(current_technical_issues(status_snapshot(),now,active_keys,financial,delayed,stuck,storage_blocked=storage_locked(cur)),rows)
        elif cmd=='revoke_sessions':
            if not re.fullmatch(r'[0-9]{1,19}',args) or not 1<=int(args)<=9223372036854775807: text='Использование: /revoke_sessions TELEGRAM_ID'
            else:
                cur.execute('UPDATE sessions SET revoked=1 WHERE chat_id=?',(int(args),)); n=cur.rowcount; audit(cur,uid,'revoke_sessions',args); text=f'Отозвано сессий: {n}.'
        elif cmd=='release_payment':
            if not args: text='После проверки в ЮKassa: /release_payment КЛЮЧ ПОДТВЕРЖДАЮ\nНе используйте, если платёж ещё обрабатывается.'
            else:
                bits=args.split(); key=bits[0]
                if len(bits)!=2 or bits[1]!='ПОДТВЕРЖДАЮ': text='Требуется явное подтверждение: /release_payment КЛЮЧ ПОДТВЕРЖДАЮ'
                else:
                    cur.execute('SELECT * FROM orders WHERE order_key=?',(key,)); o=cur.fetchone()
                    if not o: text='Заказ не найден.'
                    else:
                        lock_user(cur,o['chat_id']); cur.execute('SELECT * FROM orders WHERE order_key=?',(key,)); o=cur.fetchone()
                        cur.execute('SELECT 1 FROM payments WHERE order_key=? LIMIT 1',(key,)); payment=cur.fetchone()
                        if not o or payment or o['paid_at'] or o['status'] not in ('payment_processing','payment_review'): text='Освобождение запрещено: есть платёж или неподходящий статус.'
                        else:
                            # Keep processing_at as a historical marker; a later confirmation cannot disappear.
                            cur.execute("UPDATE orders SET status='expired',processing_at=COALESCE(processing_at,?),issue='manually_released',updated_at=? WHERE order_key=?",(now,now,key))
                            order_event(cur,key,o['status'],'expired',uid,'manual_release_verified'); audit(cur,uid,'manual_release',key); text='Заказ освобождён. Клиент может оформить новый. Старый счёт больше не принимается.'
        elif cmd=='resolve_payment':
            bits=args.split()
            if len(bits)!=2 or not bits[0].isdigit() or bits[1]!='ПОДТВЕРЖДАЮ': text='После ручной проверки: /resolve_payment ID ПОДТВЕРЖДАЮ. Это не возврат и не подтверждение заказа.'
            else:
                cur.execute("UPDATE payments SET resolved_at=? WHERE id=? AND status IN ('review','unmatched') AND resolved_at IS NULL",(now,int(bits[0]))); n=cur.rowcount; audit(cur,uid,'payment_issue_resolved',bits[0]); text=f'Отмечено проверенными: {n}. Статус заказа не изменён.'
        else: return
    respond(chat,text,markup)


# === INLINE ADMIN / STAFF PANEL (2.2.1) ===
# All mutation buttons are owner/chat/message-bound, short-lived, and single-use.
# No new database tables or background jobs. Existing command authorization is retained.
PANEL_TTL=1800
PANEL_MAX=64
PANEL_SESSIONS=OrderedDict()
PANEL_LOCK=threading.Lock()
PANEL_GROUPS={'bar':'☕ Бар','kitchen':'🍳 Кухня','both':'☕🍳 Оба направления'}
PANEL_ORDERS={'cooking':'🔥 Готовятся','scheduled':'🕒 Предзаказы','ready':'✅ Готовые за 24 ч','late':'⚠️ Просроченные','hold':'🛑 Ожидают решения о возврате','refunds':'↩️ Заказы с возвратами'}
PANEL_REPORTS={'health':'💚 Состояние сервера','storage':'💾 Хранилище и копии','queue':'📨 Очередь уведомлений','errors':'⚠️ Ошибки','payment_issues':'💳 Проблемные платежи','help':'📖 Список команд'}

def panel_button(label,*action): return (label,action)

def panel_back(page='main',*args):
    return [[panel_button('⬅️ Назад','page',page,*args)],[panel_button('🏠 Главное меню','page','main')]] if page!='main' else [[panel_button('🏠 Главное меню','page','main')]]

def panel_context(uid,chat):
    from types import SimpleNamespace
    return SimpleNamespace(from_user=SimpleNamespace(id=uid),chat=SimpleNamespace(id=chat))

def panel_until(ts):
    if ts>=4102444800: return 'до ручного отключения'
    return 'до '+saratov_now(ts).strftime('%d.%m %H:%M')

def panel_ops_text(s,admin):
    lines=[]
    for g in ('bar','kitchen'):
        l=s['load'].get(g); v=s['service'].get(g)
        lines.append(PANEL_GROUPS[g]+': '+(f'+{l["extra"]} мин, {panel_until(l["until"])}' if l else 'обычная загрузка'))
        lines.append('   '+('🛑 Приём приостановлен '+panel_until(v['until']) if v else '🟢 Приём по графику'))
    if admin: lines.append('🧪 Тест: '+('включён '+panel_until(s['test_until']) if s['test_until'] else 'выключен'))
    return '\n'.join(lines)

def panel_order_filter(kind,now):
    # Fixed SQL fragments only. All values are bound separately.
    if kind=='cooking': return "status='cooking' AND NOT refund_hold AND COALESCE(refund_decision,'')<>'cancel'",()
    if kind=='scheduled': return "status='scheduled' AND NOT refund_hold AND COALESCE(refund_decision,'')<>'cancel'",()
    if kind=='ready': return "status='ready' AND ready_at>=? AND NOT refund_hold AND COALESCE(refund_decision,'')<>'cancel'",(now-86400,)
    if kind=='late': return "status IN ('scheduled','cooking') AND NOT refund_hold AND customer_received_at IS NULL AND COALESCE(refund_decision,'')<>'cancel' AND target_at<?",(now-300,)
    if kind=='hold': return 'refund_hold',()
    if kind=='refunds': return 'refund_minor>0',()
    raise ValueError('Unknown order filter')

def panel_read_orders(admin,kind,page):
    clause,params=panel_order_filter(kind,time.time()); size=5
    with db_conn() as conn,conn.cursor() as cur:
        cur.execute('SELECT * FROM orders WHERE paid_at IS NOT NULL AND (NOT test_order OR ?) AND ('+clause+') ORDER BY '+('COALESCE(ready_at,paid_at) DESC' if kind in ('ready','refunds') else 'COALESCE(target_at,paid_at)')+',order_no LIMIT ? OFFSET ?',(admin,*params,size+1,(page-1)*size))
        return cur.fetchall()

def panel_get_order(admin,number):
    with db_conn() as conn,conn.cursor() as cur:
        cur.execute('SELECT * FROM orders WHERE order_no=? AND paid_at IS NOT NULL AND (NOT test_order OR ?)',(number,admin)); return cur.fetchone()

def panel_order_text(o):
    labels={'cooking':'⏳ Готовится','scheduled':'📅 Предзаказ','ready':'✅ Готов'}
    status=labels.get(o['status'],o['status'])
    if o.get('refund_hold'): status='🛑 Ожидает решения о возврате'
    if o.get('refund_decision')=='cancel': status='🛑 Приготовление отменено'
    lines=[order_test_prefix(o)+f'Заказ №{o["order_no"]} · {status}',f'Оплачено: {o["total_sum"]} ₽']
    if o.get('target_at'): lines.append('Готовность: '+saratov_now(o['target_at']).strftime('%d.%m %H:%M'))
    if o.get('remind_at') and o['status']=='scheduled': lines.append('Начало приготовления: '+saratov_now(o['remind_at']).strftime('%d.%m %H:%M'))
    if o.get('ready_at'): lines.append('Бариста отметил готовым: '+saratov_now(o['ready_at']).strftime('%d.%m %H:%M'))
    if o.get('customer_received_at'): lines.append('Клиент подтвердил получение: '+saratov_now(o['customer_received_at']).strftime('%d.%m %H:%M'))
    if o.get('refund_minor'): lines.append('Возврат: '+format_money(o['refund_minor'],'RUB'))
    return '\n'.join(lines)+'\n\n'+order_text(o)

def panel_command_result(uid,chat,cmd,args=''):
    # Call actual command handlers, not a second implementation of financial/ops logic.
    captured=[]
    def respond(_chat,text,markup=None): captured.append(str(text))
    message=panel_context(uid,chat)
    if cmd in ('load','service','test','refund_decision'): operations_command(message,cmd,args,respond=respond)
    else: admin_command(message,cmd,args,respond=respond)
    return '\n\n'.join(captured) or 'Действие недоступно.'

def panel_report_view(text,back,refresh=None,index=0):
    parts=split_message(text,limit=3000); index=max(0,min(index,len(parts)-1)); rows=[]
    if len(parts)>1:
        nav=[]
        if index: nav.append(panel_button('◀️','report',text,back,refresh,index-1))
        if index+1<len(parts): nav.append(panel_button('▶️','report',text,back,refresh,index+1))
        rows.append(nav)
    if refresh: rows.append([panel_button('🔄 Обновить',*refresh)])
    rows+=panel_back(*back)
    return (parts[index]+(f'\n\nСтраница {index+1}/{len(parts)}' if len(parts)>1 else ''),rows)

def panel_confirm(title,cmd,args,back):
    return ('Подтвердите действие:\n'+title,[[panel_button('✅ Подтвердить','execute',cmd,args,back)],[panel_button('❌ Отмена','page',*back)]]+panel_back())

def panel_page(uid,chat,page,*args):
    admin=is_admin(uid,chat)
    if not can_ready(uid,chat): raise PermissionError('Panel access denied')
    if not admin and page not in ('main','orders','orderlist','order','load','loadgroup','loadduration','service','servicegroup'): raise PermissionError('Admin only')
    if page=='main':
        with db_conn() as conn,conn.cursor() as cur:
            s=ops_state(cur); cur.execute("SELECT count(*) AS n FROM orders WHERE paid_at IS NOT NULL AND (NOT test_order OR ?) AND (status IN ('cooking','scheduled') OR refund_hold) AND COALESCE(refund_decision,'')<>'cancel'",(admin,)); active=cur.fetchone()['n']
            stopped=len(strict_stoplist(cur)) if admin else None
            enabled=accepting_orders(cur)
        text='☕ Calido Coffee · '+('Администрирование' if admin else 'Рабочая панель')+'\nВерсия 2.2.3\n\n'+f'📦 Незавершённых заказов: {active}\n'+(f'🛑 Позиций в стопе: {stopped}\n' if admin else '')+('🟢 Общий приём разрешён (по графику)' if enabled else '🔴 Общий приём заблокирован')+'\n\n'+panel_ops_text(s,admin)
        rows=[[panel_button('📦 Заказы','page','orders')]]
        if admin: rows[0].append(panel_button('🛑 Стоп-лист','page','stop'))
        rows.append([panel_button('⏱ Загрузка','page','load'),panel_button('🟢 Приём заказов','page','service')])
        if admin: rows.extend([[panel_button('💳 Финансы','page','finance'),panel_button('🧪 Тестовый режим','page','test')],[panel_button('📊 Диагностика','page','diagnostics'),panel_button('⚙️ Настройки','page','settings')]])
        rows.append([panel_button('🔄 Обновить','page','main')]); return text,rows
    if page=='orders':
        kinds=['cooking','scheduled','ready','late']+(['hold','refunds'] if admin else [])
        return '📦 Заказы\nВыберите раздел:',[[panel_button(PANEL_ORDERS[k],'page','orderlist',k,1)] for k in kinds]+panel_back()
    if page=='orderlist':
        kind,num=args; num=max(1,min(int(num),10000))
        if not admin and kind in ('hold','refunds'): raise PermissionError('Admin only')
        found=panel_read_orders(admin,kind,num); rows=[]; lines=[PANEL_ORDERS[kind]+f' · стр. {num}']
        for o in found[:5]:
            n=o['order_no']; label=f'№{n} · {o["total_sum"]} ₽'+(' · тест' if o.get('test_order') else '')
            if o.get('target_at'): label+=' · '+saratov_now(o['target_at']).strftime('%d.%m %H:%M')
            rows.append([panel_button(label,'page','order',n,kind,num)])
        if not found: lines.append('Заказов нет на этой странице.')
        nav=[]
        if num>1: nav.append(panel_button('◀️','page','orderlist',kind,num-1))
        if len(found)>5 and num<10000: nav.append(panel_button('▶️','page','orderlist',kind,num+1))
        if nav: rows.append(nav)
        rows.append([panel_button('🔄 Обновить','page','orderlist',kind,num)])
        return '\n'.join(lines),rows+panel_back('orders')
    if page=='order':
        n,kind,num=args; back=('orderlist',kind,num); o=panel_get_order(admin,n)
        if not o: return 'Заказ не найден.',panel_back(*back)
        rows=[]
        if o['status']=='cooking' and not o['refund_hold'] and o.get('refund_decision')!='cancel': rows.append([panel_button('✅ Отметить готовым','confirm',f'Заказ №{n} действительно готов? Клиент получит уведомление.','ready',str(n),back)])
        if admin and o.get('refund_hold'):
            rows.extend([[panel_button('Продолжить без повторной оплаты','confirm',f'Разрешить выдачу заказа №{n} без повторной оплаты?','refund_decision',f'{n} continue',back)],[panel_button('Отменить приготовление','confirm',f'Отменить приготовление заказа №{n}? Возврат уже зарегистрирован.','refund_decision',f'{n} cancel',back)]])
        rows.append([panel_button('🔄 Обновить','page','order',n,kind,num)])
        # Full receipt can exceed Telegram's text limit; preserve all pages with action buttons on summary.
        text=panel_order_text(o); parts=split_message(text,limit=3000)
        if len(parts)>1: rows.append([panel_button('📄 Полный состав','report',text,('order',n,kind,num),None,0)])
        return parts[0]+('\n… полный состав по кнопке ниже' if len(parts)>1 else ''),rows+panel_back(*back)
    if page in ('stop','stopcat','stopshow'):
        with db_conn() as conn,conn.cursor() as cur: stopped=strict_stoplist(cur)
        if page=='stop':
            rows=[[panel_button(label,'page','stopcat',key) for key,label in list(CATEGORY_LABELS.items())[i:i+2]] for i in range(0,len(CATEGORY_LABELS),2)]
            rows.extend([[panel_button('📋 Что сейчас в стопе','page','stopshow')],[panel_button('🗑 Очистить весь стоп-лист','confirm','Вернуть все позиции в меню?','stop_clear','',('stop',))]])
            return f'🛑 Стоп-лист\nПозиций в стопе: {len(stopped)}',rows+panel_back()
        if page=='stopshow':
            text='🛑 Сейчас в стопе:\n'+('\n'.join('🔴 '+MENU_CATALOG[p]['title'] for p in sorted(stopped) if p in MENU_CATALOG) or 'Пусто.')
            return panel_report_view(text,('stop',),('page','stopshow'))
        cat=args[0]
        if cat not in CATEGORY_LABELS: raise ValueError('Unknown category')
        return CATEGORY_LABELS[cat]+'\n🔴 В стопе · 🟢 В меню',[[panel_button(('🔴 ' if p in stopped else '🟢 ')+v['title'],'stop_set',cat,p,p not in stopped)] for p,v in MENU_CATALOG.items() if v['category']==cat]+panel_back('stop')
    if page in ('load','service','loadgroup','servicegroup','loadduration','test'):
        with db_conn() as conn,conn.cursor() as cur: s=ops_state(cur)
        status=panel_ops_text(s,admin)
        if page in ('load','service'):
            return ('⏱ Загрузка' if page=='load' else '🟢 Приём заказов')+'\n\n'+status+'\n\nВыберите направление:',[[panel_button(label,'page',page+'group',g)] for g,label in PANEL_GROUPS.items()]+panel_back()
        if page=='loadgroup':
            g=args[0]; rows=[[panel_button('0 мин.','confirm',PANEL_GROUPS[g]+': обычная загрузка','load',g+' 0',('load',))]]
            rows.append([panel_button(f'+{m} мин.','page','loadduration',g,m) for m in (5,10,20)])
            return PANEL_GROUPS[g]+'\nДополнительное время приготовления:\n\n'+status,rows+panel_back('load')
        if page=='loadduration':
            g,m=args; return f'{PANEL_GROUPS[g]} · +{m} мин.\nВыберите срок:',[[panel_button(f'{d} мин.','confirm',f'{PANEL_GROUPS[g]}: +{m} мин на {d} мин. Оплаченные заказы не изменятся.','load',f'{g} {m} {d}',('load',))] for d in (30,60,120)]+panel_back('loadgroup',g)
        if page=='servicegroup':
            g=args[0]; options=[('🛑 На 30 минут','30'),('🛑 На 60 минут','60'),('🛑 На 120 минут','120'),('🌙 До конца дня','day')]+([('🔴 До ручного включения','manual')] if admin else [])+[('🟢 Возобновить','off')]
            return PANEL_GROUPS[g]+'\n\n'+status,[[panel_button(label,'confirm',PANEL_GROUPS[g]+': '+label+'. Оплаченные заказы не изменятся; глобальные ограничения сохраняются.','service',g+' '+v,('service',))] for label,v in options]+panel_back('service')
        options=[('На 30 минут','30'),('На 60 минут','60'),('На 120 минут','120'),('До ручного выключения','manual'),('🛑 Выключить','off')]
        return '🧪 Тестовый режим\n'+('Включён '+panel_until(s['test_until']) if s['test_until'] else 'Выключен')+'\nОплата реальная. Меняется только маршрутизация новых заказов администратора.',[[panel_button(label,'confirm','Тестовый режим: '+label+'. Реальные платежи сохраняются.','test',v,('test',))] for label,v in options]+panel_back()
    if page=='finance':
        rows=[[panel_button('Сегодня','read','payments','today',('finance',)),panel_button('Вчера','read','payments','yesterday',('finance',))],[panel_button('Последние 7 дней','read','payments','week',('finance',)),panel_button('Текущий месяц','read','payments','month',('finance',))],[panel_button('📅 Выбрать дату','page','dates')],[panel_button('↩️ Возвраты по заказам','page','orderlist','refunds',1)],[panel_button('⚠️ Проблемные платежи','read','payment_issues','',('finance',))],[panel_button('🔄 Сверка ЮKassa','confirm','Запросить сверку ЮKassa? Деньги не списываются.','reconcile','',('finance',))]]
        return '💳 Финансы\nОтчёты и сверка платежей. Возвраты оформляются в личном кабинете ЮKassa.',rows+panel_back()
    if page=='dates':
        now=saratov_now(); rows=[]
        for i in range(0,14,2):
            rows.append([panel_button((now-timedelta(days=j)).strftime('%d.%m.%Y'),'read','payments',(now-timedelta(days=j)).strftime('%Y-%m-%d'),('dates',)) for j in (i,i+1)])
        return '📅 Выберите дату (последние 14 дней).\nДля любой другой даты: /payments ГГГГ-ММ-ДД',rows+panel_back('finance')
    if page=='diagnostics':
        return '📊 Диагностика',[[panel_button(label,'read',cmd,'',('diagnostics',))] for cmd,label in PANEL_REPORTS.items() if cmd!='help']+panel_back()
    if page=='settings':
        return '⚙️ Настройки\nДля операций, требующих ввода ID или ручной проверки, сохранены текстовые команды.',[[panel_button('👥 Управление сессиями','page','sessions')],[panel_button('🔐 Защита хранилища','page','storage_settings')],[panel_button('💳 Ручные решения по платежам','page','manual_payment')],[panel_button('📖 Список команд','read','help','',('settings',))]]+panel_back()
    if page=='sessions': return '👥 Управление сессиями\n/myid — ваш ID\n/revoke_sessions TELEGRAM_ID — отозвать сессии указанного клиента.\nПроверьте ID перед вводом.',panel_back('settings')
    if page=='storage_settings':
        return '🔐 Защита хранилища\nТекущий статус диска контейнера доступен по кнопке ниже (ручной замер: /storage volume ИСПОЛЬЗОВАНО_МБ ВСЕГО_МБ).\nРазблокировка возможна только после проверки порога.',[[panel_button('💾 Текущий отчёт','read','storage','',('storage_settings',))],[panel_button('Снять блокировку','confirm','Снять защитную блокировку? Требуется свежий замер ниже 85%.','storage','resume ПОДТВЕРЖДАЮ',('storage_settings',))]]+panel_back('settings')
    if page=='manual_payment': return '💳 Ручные решения\nСначала сверить платёж в ЮKassa.\n/release_payment КЛЮЧ ПОДТВЕРЖДАЮ — только после проверки, что платёж не состоялся.\n/resolve_payment ID ПОДТВЕРЖДАЮ — отметить аномалию проверенной.\nЭти опасные команды оставлены ручными.',panel_back('settings')
    raise ValueError('Unknown panel page')

def panel_action(uid,chat,action):
    admin=is_admin(uid,chat); op,*args=action
    if not can_ready(uid,chat): raise PermissionError('Panel access denied')
    if op=='page': return panel_page(uid,chat,*args)
    if op=='report': return panel_report_view(*args)
    if op in ('read','confirm','execute'):
        cmd=args[1] if op=='confirm' else args[0]
        if cmd not in ('load','service','ready') and not admin: raise PermissionError('Admin only')
        if op=='confirm': return panel_confirm(*args)
        if op=='read':
            cmd,arg,back=args
            if cmd not in PANEL_REPORTS and cmd!='payments': raise ValueError('Unknown report')
            return panel_report_view(panel_command_result(uid,chat,cmd,arg),back,('read',cmd,arg,back))
        cmd,arg,back=args
        if cmd=='ready':
            o=mark_staff_ready(uid,number=int(arg),allow_test=admin); text=f'✅ Заказ №{arg} готов. Уведомление в очереди.' if o else 'Заказ уже готов или недоступен для этого действия.'
        elif cmd=='stop_clear':
            with db_conn() as conn,conn.cursor() as cur:
                cur.execute('DELETE FROM stop_list'); audit(cur,uid,'stoplist_clear')
            invalidate_stoplist(); text='Стоп-лист очищен.'
        elif cmd in ('load','service','test','refund_decision','reconcile','storage'): text=panel_command_result(uid,chat,cmd,arg)
        else: raise ValueError('Unknown action')
        return panel_report_view(text,back)
    if op=='stop_set':
        if not admin: raise PermissionError('Admin only')
        cat,pid,desired=args
        if cat not in CATEGORY_LABELS or pid not in MENU_CATALOG or MENU_CATALOG[pid]['category']!=cat: raise ValueError('Unknown product')
        with db_conn() as conn,conn.cursor() as cur:
            stop_set_item(cur,uid,pid,desired)
        invalidate_stoplist(); return panel_page(uid,chat,'stopcat',cat)
    raise ValueError('Unknown panel action')

def panel_markup(session,rows):
    markup=InlineKeyboardMarkup(); actions=[]
    for row in rows:
        buttons=[]
        for label,action in row:
            data=f'ap:{session["sid"]}:{session["revision"]}:{len(actions)}'
            if len(data.encode())>64: raise ValueError('Callback too long')
            actions.append(action); buttons.append(InlineKeyboardButton(label,callback_data=data))
        if buttons: markup.row(*buttons)
    session['actions']=actions
    return markup

def panel_open(message):
    uid=message.from_user.id; chat=message.chat.id
    if not can_ready(uid,chat): denied_action(uid,'panel'); return
    text,rows=panel_page(uid,chat,'main')
    session={'sid':secrets.token_hex(8),'uid':uid,'chat':chat,'message':None,'revision':1,'until':time.monotonic()+PANEL_TTL,'lock':threading.Lock(),'actions':[]}
    with session['lock']:
        with PANEL_LOCK:
            for k,v in list(PANEL_SESSIONS.items()):
                if v['until']<=time.monotonic() or (v['uid']==uid and v['chat']==chat): PANEL_SESSIONS.pop(k,None)
            while len(PANEL_SESSIONS)>=PANEL_MAX: PANEL_SESSIONS.popitem(last=False)
            PANEL_SESSIONS[session['sid']]=session
        try:
            sent=bot.send_message(chat,text,reply_markup=panel_markup(session,rows)); session['message']=sent.message_id
        except Exception:
            with PANEL_LOCK: PANEL_SESSIONS.pop(session['sid'],None)
            raise

def panel_callback(call):
    uid=call.from_user.id; chat=call.message.chat.id
    if not can_ready(uid,chat): denied_action(uid,'panel'); callback_reply(call,'Нет доступа.'); return
    match=re.fullmatch(r'ap:([0-9a-f]{16}):([0-9]{1,10}):([0-9]{1,4})',call.data)
    if not match: callback_reply(call,'Кнопка устарела. Откройте /admin.'); return
    sid,rev,idx=match.groups(); rev=int(rev); idx=int(idx)
    with PANEL_LOCK: session=PANEL_SESSIONS.get(sid)
    if not session or session['uid']!=uid or session['chat']!=chat:
        callback_reply(call,'Откройте собственную панель /admin.'); return
    if not session['lock'].acquire(False): callback_reply(call,'Предыдущее действие ещё выполняется.'); return
    try:
        with PANEL_LOCK: current=PANEL_SESSIONS.get(sid) is session
        if not current or session['message']!=call.message.message_id or session['until']<=time.monotonic() or rev!=session['revision'] or idx>=len(session['actions']):
            callback_reply(call,'Кнопка устарела. Используйте свежую панель /admin.'); return
        action=session['actions'][idx]; session['revision']+=1; session['actions']=[]; session['until']=time.monotonic()+PANEL_TTL
        callback_reply(call)
        try: text,rows=panel_action(uid,chat,action)
        except Exception as e:
            report_error('admin_panel',e); text='Не удалось подтвердить результат действия. Проверьте текущее состояние перед повтором.'; rows=panel_back()
        markup=panel_markup(session,rows)
        bot.edit_message_text(text,chat,call.message.message_id,reply_markup=markup)
    finally: session['lock'].release()


def sync_default_menu_button(tenure):
    """Use one URL for /start and the global button. Keep the existing button caption."""
    try:
        if not tenure.is_set(): return False
        current = bot.get_chat_menu_button()
        if not tenure.is_set(): return False
        text = getattr(current, 'text', None) or 'Calido'
        if getattr(current, 'type', None) != 'web_app' or getattr(getattr(current, 'web_app', None), 'url', None) != MENU_URL:
            if not bot.set_chat_menu_button(menu_button=MenuButtonWebApp(type='web_app',text=text,web_app=WebAppInfo(url=MENU_URL))):
                raise RuntimeError('menu sync not confirmed')
        with state_lock:
            if not tenure.is_set(): return False
            state['menu_sync_ok'] = True
        log.info('menu_button_synced version=%s', MINI_APP_VERSION)
        return True
    except Exception as e:
        with state_lock:
            if tenure.is_set(): state['menu_sync_ok'] = False
        report_error('menu_button_sync',e)
        return False


def reset_private_menu_override(chat_id):
    # Drop a stale per-chat override, so future global version bumps also reach this chat.
    # If global sync is not confirmed, preserve the current private button; /start still has a fresh URL.
    if status_snapshot()['menu_sync_ok'] is not True: return
    try:
        if not bot.set_chat_menu_button(chat_id=chat_id,menu_button=MenuButtonDefault(type='default')):
            raise RuntimeError('private menu sync not confirmed')
    except Exception as e: report_error('menu_button_private',e)


def ordinary_update(update):
    try:
        call=update.callback_query
        if call and call.message and call.from_user:
            if not take_rate(('callback',call.from_user.id),30): callback_reply(call,'Слишком много действий.'); return
            if isinstance(call.data,str) and call.data.startswith('ap:'): panel_callback(call)
            elif isinstance(call.data,str) and call.data.startswith('sl_'): stop_callback(call)
            elif isinstance(call.data,str) and call.data.startswith('ready_'): ready_callback(call)
            else: callback_reply(call)
            return
        m=update.message
        if not m or not m.text or not m.from_user or not m.text.startswith('/'): return
        if not take_rate(('command',m.from_user.id),15): return
        first,_,args=m.text.partition(' '); cmd=first[1:].split('@',1)[0].lower(); args=args.strip()
        if cmd=='admin': panel_open(m); return
        if cmd=='myid': send_text(m.chat.id,f'Ваш Telegram ID: {m.from_user.id}\nID этого чата: {m.chat.id}'); return
        if cmd=='start':
            if m.chat.type!='private': return
            try:
                tmp=bot.send_message(m.chat.id,'⏳',reply_markup=ReplyKeyboardRemove()); bot.delete_message(m.chat.id,tmp.message_id)
            except Exception: pass
            markup=InlineKeyboardMarkup(); markup.add(InlineKeyboardButton('☕️ Открыть меню Calido coffee',web_app=WebAppInfo(url=MENU_URL)))
            bot.send_message(m.chat.id,'Привет! Это Calido coffee🤎 Твой вкусный кофе и завтраки уже ждут в меню!',reply_markup=markup)
            reset_private_menu_override(m.chat.id); return
        if cmd in ('load','service','test','refund_decision'):
            operations_command(m,cmd,args); return
        if cmd in ('active_orders','ready'):
            staff_order_command(m,cmd,args); return
        admin_command(m,cmd,args)
    except Exception as e:
        report_error('telegram_command',e)
        if update.callback_query: callback_reply(update.callback_query,'Временная ошибка. Попробуйте снова.')
        elif update.message and update.message.from_user and can_ready(update.message.from_user.id,update.message.chat.id):
            try: bot.send_message(update.message.chat.id,'Временная ошибка выполнения команды. Проверьте логи Bothost.')
            except Exception: pass

# === LONG POLLING С СОХРАНЕНИЕМ ПЛАТЕЖЕЙ ДО ПОДТВЕРЖДЕНИЯ OFFSET ===
# One process/replica only. Payment updates are synchronous and not acknowledged before commit.
command_executor=ThreadPoolExecutor(max_workers=2,thread_name_prefix='calido-command')
command_slots=threading.BoundedSemaphore(10)

def queue_command(update):
    if not command_slots.acquire(False):
        # Non-financial UI commands can be repeated; never let a command flood block payment handling.
        return
    try:
        future=command_executor.submit(ordinary_update,update)
        future.add_done_callback(lambda _:command_slots.release())
    except Exception: command_slots.release(); raise

_poll_thread_lock = threading.Lock()

@contextmanager
def polling_leadership():
    # Single-instance OS file lock next to the SQLite database (+ in-process guard).
    if not _poll_thread_lock.acquire(blocking=False):
        yield None
        return
    fd = None
    locked = False
    try:
        lock_path = DB_PATH + '.poll.lock'
        parent = os.path.dirname(os.path.abspath(lock_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = open(lock_path, 'a+', encoding='utf-8')
        if fcntl is not None:
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                locked = False
        else:
            locked = True
        yield fd if locked else None
    finally:
        if fd is not None:
            if locked and fcntl is not None:
                try:
                    fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fd.close()
            except OSError:
                pass
        _poll_thread_lock.release()


def check_poll_connection(leader):
    if leader is None or leader.closed:
        raise sqlite3.OperationalError('Polling lock handle closed')


def run_bot():
    offset=None
    waiting=False
    menu_future=None
    fail_uid, fail_count = None, 0
    while True:
        try:
            with polling_leadership() as leader:
                if leader is None:
                    if not waiting: log.info('poll_lock_waiting: previous instance still owns polling')
                    waiting=True
                else:
                    waiting=False
                    heartbeat('poll_leader',True)
                    log.info('poll_lock_acquired')
                    tenure=threading.Event(); tenure.set()
                    try:
                        menu_attempt=0.
                        while True:
                            check_poll_connection(leader)
                            # Run network calls off the financial polling thread. Only one sync task at a time.
                            if (status_snapshot()['menu_sync_ok'] is not True and time.monotonic() >= menu_attempt
                                    and (menu_future is None or menu_future.done())):
                                menu_future=command_executor.submit(sync_default_menu_button,tenure)
                                menu_attempt=time.monotonic()+300
                            try:
                                updates=bot.get_updates(offset=offset,limit=20,timeout=25,long_polling_timeout=20,allowed_updates=['message','pre_checkout_query','callback_query'])
                            except Exception as e:
                                report_error('telegram_poll',e)
                                heartbeat('poll',0.)
                                time.sleep(15 if getattr(e,'error_code',None)==409 else 3)
                                continue
                            # On loss of the lock session during long polling, don't process this batch or advance offset.
                            check_poll_connection(leader)
                            heartbeat('poll')
                            for upd in updates:
                                try:
                                    check_poll_connection(leader)
                                    is_payment = bool(upd.message and upd.message.successful_payment)
                                    if upd.pre_checkout_query: checkout(upd.pre_checkout_query)
                                    elif is_payment:
                                        record_successful_payment(upd.message)  # do not advance offset before commit
                                    else: queue_command(upd)
                                    offset=upd.update_id+1
                                    fail_uid, fail_count = None, 0
                                    heartbeat('poll')
                                except (sqlite3.Error, OSError) as e:
                                    check_poll_connection(leader)
                                    report_error('telegram_update',e)
                                    if fail_uid == upd.update_id: fail_count += 1
                                    else: fail_uid, fail_count = upd.update_id, 1
                                    if fail_count == 5 and ADMIN_ID:
                                        try: bot.send_message(ADMIN_ID, f'🚨 Ошибка БД при обработке события Telegram #{upd.update_id}. Проверьте Bothost.')
                                        except Exception: pass
                                    time.sleep(3)
                                    break
                                except Exception as e:
                                    report_error('telegram_update',e)
                                    if fail_uid == upd.update_id: fail_count += 1
                                    else: fail_uid, fail_count = upd.update_id, 1
                                    if fail_count == 3 and ADMIN_ID:
                                        try: bot.send_message(ADMIN_ID, f'🚨 Сбой обработки события Telegram #{upd.update_id} ({type(e).__name__}). Проверьте логи Bothost.')
                                        except Exception: pass
                                    # Never silently drop a confirmed payment; skip poison non-payment updates after 3 crashes.
                                    if not (upd.message and upd.message.successful_payment) and fail_count >= 3:
                                        offset = upd.update_id + 1
                                        fail_uid, fail_count = None, 0
                                    time.sleep(3)
                                    break
                    finally:
                        with state_lock:
                            tenure.clear()
                            state['poll_leader'] = False
                            state['poll'] = 0.
                            state['menu_sync_ok'] = None
        except Exception as e:
            report_error('poll_lock',e)
        time.sleep(POLL_LOCK_RETRY)

if __name__=='__main__':
    if not PAYMENT_TOKEN: raise RuntimeError('PAYMENT_TOKEN не задан')
    if ADMIN_ID<=0: raise RuntimeError('ADMIN_ID должен быть личным положительным Telegram ID')
    if any(x<=0 for x in BARISTA_USER_IDS): raise RuntimeError('BARISTA_USER_IDS: нужны личные положительные ID')
    init_db()
    for name,target in [('poll',run_bot),('outbox',outbox_loop),('scheduler',scheduler_loop),('reconcile',reconcile_loop),('monitor',monitor_loop)]:
        threading.Thread(name=name,target=target,daemon=True).start()
    serve(app,host='0.0.0.0',port=int(os.environ.get('PORT','3000')),threads=16,max_request_body_size=131072,channel_timeout=30)
