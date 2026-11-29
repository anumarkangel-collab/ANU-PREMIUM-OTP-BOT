import asyncio
import html
import logging
import os
import re
import random
import json
import time
import pyotp
import httpx
from keep_alive import keep_alive
from supabase import create_client, Client
from telegram import (
    Update,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    CopyTextButton,
)
from telegram.error import Forbidden, RetryAfter, BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# --- Configuration via Environment Variables ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip(" '\"")

# Safely parse ADMIN_ID, removing any accidental quotes or spaces
_admin_raw = os.getenv("ADMIN_ID", "0").strip(" '\"")
ADMIN_ID = int(_admin_raw) if _admin_raw.isdigit() else 0

# Safely parse CHANNEL_CHAT_ID (handling negative chat IDs for channels/groups)
_channel_raw = os.getenv("CHANNEL_CHAT_ID", "0").strip(" '\"")
CHANNEL_CHAT_ID = int(_channel_raw) if _channel_raw.lstrip("-").isdigit() else 0

CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/").strip(" '\"")

ZEBRASMS_API_KEY = os.getenv("ZEBRASMS_API_KEY", "Q32FDUSCCGF").strip(" '\"")
ZEBRASMS_BASE_URL = os.getenv("ZEBRASMS_BASE_URL", "https://api.zebrasms.com/api/v1").strip(" '\"")

MKNETWORK_API_KEY = os.getenv("MKNETWORK_API_KEY", "").strip(" '\"")
MKNETWORK_BASE_URL = os.getenv("MKNETWORK_BASE_URL", "https://mknetworkbd.com/api/v2/public").strip(" '\"")

ZENEX_API_KEY = os.getenv("ZENEX_API_KEY", "").strip(" '")
ZENEX_CORE_BASE_URL = os.getenv("ZENEX_CORE_BASE_URL", "https://api.zenexnetwork.com").strip(" '")
ZENEX_WEB_BASE_URL = os.getenv("ZENEX_WEB_BASE_URL", "https://www.zenexnetwork.com").strip(" '")

SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@anstans").strip(" '\"")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip(" '\"")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip(" '\"")

# Optional comma-separated group chat IDs for 30-minute DB range country broadcasts
_groups_raw = os.getenv("BROADCAST_GROUP_IDS", "").strip(" '\"")
known_group_ids: set[int] = {
    int(gid.strip())
    for gid in _groups_raw.split(",")
    if gid.strip().lstrip("-").isdigit()
}

# Force-Join Channels & Groups Configuration
# Format in env FORCE_JOIN_CHATS (JSON list or semicolon-separated entries):
#   JSON: [{"chat_id": -1001234567890, "url": "https://t.me/+xxxx", "title": "Main Group"}]
#   Text: -1001234567890|https://t.me/+xxxx|Main Group; @mychannel|https://t.me/mychannel|Main Channel
# If FORCE_JOIN_CHATS is empty, falls back automatically to CHANNEL_CHAT_ID / CHANNEL_URL and tracked groups.
def _load_force_join_chats() -> list[dict]:
    raw = os.getenv("FORCE_JOIN_CHATS", "").strip(" '\"")
    parsed: list[dict] = []
    if raw:
        if raw.startswith("["):
            try:
                items = json.loads(raw)
                if isinstance(items, list):
                    for idx, item in enumerate(items, start=1):
                        if not isinstance(item, dict):
                            continue
                        cid_raw = str(item.get("chat_id", "")).strip()
                        if not cid_raw:
                            continue
                        cid = int(cid_raw) if cid_raw.lstrip("-").isdigit() else cid_raw
                        url = str(
                            item.get("url")
                            or (f"https://t.me/{cid_raw.lstrip('@')}" if isinstance(cid, str) else "")
                        ).strip()
                        title = str(item.get("title") or f"Channel / Group {idx}").strip()
                        if url:
                            parsed.append({"chat_id": cid, "url": url, "title": title})
            except Exception as e:
                logging.error(f"Failed to parse FORCE_JOIN_CHATS JSON: {e}")
        else:
            for idx, entry in enumerate(raw.split(";"), start=1):
                entry = entry.strip()
                if not entry:
                    continue
                parts = [p.strip() for p in entry.split("|")]
                cid_raw = parts[0]
                if not cid_raw:
                    continue
                cid = int(cid_raw) if cid_raw.lstrip("-").isdigit() else cid_raw
                url = parts[1] if len(parts) > 1 and parts[1] else (
                    f"https://t.me/{cid_raw.lstrip('@')}" if isinstance(cid, str) else ""
                )
                title = parts[2] if len(parts) > 2 and parts[2] else f"Channel / Group {idx}"
                if url:
                    parsed.append({"chat_id": cid, "url": url, "title": title})
    return parsed


FORCE_JOIN_CHATS: list[dict] = _load_force_join_chats()
FORCE_JOIN_ALLOWED_STATUSES = {"creator", "administrator", "member"}

# Initialize Supabase Client
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

# --- Global State & Async Queue ---
active_allocations = {}
seen_messages = set()
seen_mk_sms_ids = set()
MAX_SEEN_SIZE = 5000

# 30-minute per-country broadcast state for DB-saved ranges
COUNTRY_BROADCAST_COOLDOWN_SECONDS = 1800.0
last_country_broadcast_at: dict[str, float] = {}
_country_broadcast_lock = asyncio.Lock()

# High-throughput asynchronous dispatch queue
otp_dispatch_queue = asyncio.Queue()

# Track active background tasks per allocation key to prevent duplicate workers
active_worker_tasks = {}

# Fake OTP Generator State & Settings
fake_otp_settings = {
    "enabled": False,
    "interval": 15,
}

# Auto-Ranging Cache & Background Refresh State
LIVEACCESS_CACHE_TTL_SECONDS = 45.0
LIVEACCESS_REFRESH_INTERVAL_SECONDS = 30.0
_liveaccess_cache = {
    "ranges": [],
    "zebra_live_rows": [],
    "mk_access_items": [],
    "zenex_active_ranges": [],
    "updated_at": 0.0,
}
_liveaccess_lock = asyncio.Lock()

# Fallback default ranges for ZebraSMS
DEFAULT_RANGES_ZEBRA = [
    {"service": "WhatsApp", "country": "Ivory Coast", "flag": "🇨🇮", "range": "22501XXX", "provider": "zebrasms"},
]

# --- Social Media Sender ID Filter ---
BLOCKED_NON_SOCIAL_SENDERS = {
    "binance", "bybit", "kucoin", "okx", "coinbase", "kraken", "huobi", "htx",
    "mexc", "gate", "bitget", "crypto", "paypal", "wise", "revolut", "cashapp",
}

SOCIAL_MEDIA_KEYWORDS = (
    "facebook", "fb", "whatsapp", "wa", "instagram", "insta", "ig",
    "telegram", "tg", "tiktok", "snapchat", "snap", "twitter", "x.com",
    "linkedin", "viber", "line", "zalo", "wechat", "kakao", "messenger",
    "threads", "discord", "imo",
)


def is_allowed_social_sender(sender_name: str) -> bool:
    name = (sender_name or "").strip()
    if not name:
        return False
    lower = name.lower()
    if any(blocked in lower for blocked in BLOCKED_NON_SOCIAL_SENDERS):
        return False
    return any(kw in lower for kw in SOCIAL_MEDIA_KEYWORDS)


# --- Global Name Generator Helper (1,000 First Names & 1,000 Last Names) ---
FIRST_NAMES_1000 = [
    "Getu", "Ashenafi", "Noah", "Darge", "Ethan", "Bereket", "Mason", "Logan",
    "Emma", "Sophia", "Olivia", "Mewuded", "Mia", "Isabella", "Belayneh", "Kalkidan",
    "Mekdes", "Benjamin", "Elijah", "Girma", "Charlotte", "Amelia", "Tagay", "Abebe",
    "Kebede", "Tigist", "Selamawit", "Yohannes", "Dawit", "Tadesse", "Hanna", "Meron",
    "Biniyam", "Samuel", "Kidist", "Solomon", "Rahel", "Eyob", "Abel", "Saron",
    "Nahom", "Eyerusalem", "Mikiyas", "Tsion", "Natnael", "Bethlehem", "Henok", "Hiwot",
    "Yonatan", "Lidya", "Amanuel", "Bezawit", "Fikadu", "Alemitu", "Getachew", "Meseret",
    "Tesfaye", "Zewditu", "Worku", "Almaz", "Habtamu", "Aster", "Mulu", "Genet",
    "Tsegaye", "Tirunesh", "Ayalew", "Birtukan", "Wondimu", "Senait", "Demeke", "Frehiwot",
    "Kassa", "Etalemahu", "Gashaw", "Mebrat", "Shiferaw", "Tigest", "Addisu", "Yordanos",
    "Liam", "Oliver", "James", "Henry", "Lucas", "Alexander", "Sebastian", "Jack",
    "Owen", "Theodore", "Mateo", "Leo", "Aiden", "Samuel", "Wyatt", "John",
    "Julian", "Levi", "Isaac", "Gabriel", "Anthony", "Dylan", "Lincoln", "Jaxon",
    "Asher", "Christopher", "Josiah", "Andrew", "Thomas", "Joshua", "Ezra", "Hudson",
    "Charles", "Caleb", "Isaiah", "Ryan", "Nathan", "Adrian", "Christian", "Maverick",
    "Colton", "Elias", "Aaron", "Eli", "Landon", "Jonathan", "Nolan", "Hunter",
    "Cameron", "Connor", "Brooks", "Jordan", "Angel", "Roman", "Easton", "Wesley",
    "Ian", "Jason", "Axel", "Beckett", "Silas", "Sawyer", "Declan", "Waylon",
    "Weston", "Evan", "Emmett", "Harrison", "Micah", "Ryder", "Beau", "Damian",
    "Greyson", "Jasper", "Braxton", "Kaiden", "Zayden", "Kayden", "Parker", "Bentley",
    "Ava", "Evelyn", "Harper", "Camila", "Gianna", "Abigail", "Luna", "Ella",
    "Elizabeth", "Sofia", "Emily", "Avery", "Mila", "Scarlett", "Eleanor", "Madison",
    "Layla", "Penelope", "Aria", "Chloe", "Grace", "Ellie", "Nora", "Hazel",
    "Zoey", "Riley", "Victoria", "Lily", "Aurora", "Violet", "Nova", "Hannah",
    "Emilia", "Zoe", "Stella", "Everly", "Isla", "Leah", "Lillian", "Addison",
    "Willow", "Lucy", "Paisley", "Natalie", "Naomi", "Eliana", "Brooklyn", "Elena",
    "Aubrey", "Claire", "Ivy", "Kinsley", "Audrey", "Maya", "Genesis", "Skylar",
    "Bella", "Aaliyah", "Madelyn", "Savannah", "Anna", "Delilah", "Caroline", "Kennedy",
    "Valentina", "Ruby", "Sophie", "Alice", "Gabriella", "Sadie", "Ariana", "Allison",
    "Hailey", "Autumn", "Nevaeh", "Natalia", "Quinn", "Josephine", "Sarah", "Cora",
    "Emery", "Samantha", "Piper", "Leilani", "Eva", "Everleigh", "Madeline", "Lydia",
    "Jade", "Peyton", "Brielle", "Adeline", "Vivian", "Rylee", "Clara", "Raelynn",
    "Melanie", "Melody", "Julia", "Athena", "Maria", "Liliana", "Arya", "Elise",
    "Mohamed", "Ahmed", "Ali", "Omar", "Youssef", "Ibrahim", "Mahmoud", "Mustafa",
    "Hassan", "Hussein", "Tariq", "Zayd", "Bilal", "Hamza", "Karim", "Adel",
    "Amir", "Samir", "Rami", "Nabil", "Fadi", "Walid", "Rashid", "Sami",
    "Fatima", "Aisha", "Mariam", "Zainab", "Layla", "Noor", "Yasmin", "Huda",
    "Salma", "Nadia", "Amira", "Rania", "Dina", "Samira", "Farida", "Leila",
    "Amina", "Khadija", "Mona", "Hana", "Reem", "Sana", "Lina", "Jamila",
    "Chinedu", "Emeka", "Obinna", "Ikechukwu", "Kelechi", "Uche", "Nnamdi", "Chidi",
    "Tunde", "Segun", "Femi", "Ade", "Kunle", "Bamidele", "Yemi", "Rotimi",
    "Kwame", "Kofi", "Kwabena", "Yaw", "Kojo", "Akosua", "Ama", "Efua",
    "Adjoa", "Abena", "Chioma", "Ngozi", "Amaka", "Ifunanya", "Chidinma", "Zainab",
    "Sibusiso", "Sipho", "Thabo", "Bongani", "Lehlohonolo", "Kgosi", "Kagiso", "Katlego",
    "Lerato", "Naledi", "Refilwe", "Thandi", "Nomusa", "Zanele", "Ayanda", "Buhle",
    "Kamau", "Mwangi", "Njoroge", "Ochieng", "Otieno", "Wanjiku", "Njeri", "Wambui",
    "Akinyi", "Auma", "Juma", "Baraka", "Amani", "Zawadi", "Neema", "Furaha",
    "Jean", "Pierre", "Luc", "Marc", "Paul", "Henri", "Louis", "Antoine",
    "Claude", "Michel", "Philippe", "Julien", "Nicolas", "Thomas", "Sebastien", "Laurent",
    "Marie", "Claire", "Sophie", "Camille", "Julie", "Celeste", "Amelie", "Margaux",
    "Manon", "Chloe", "Lea", "Ines", "Lou", "Adele", "Jeanne", "Marguerite",
    "Lukas", "Leon", "Tim", "Finn", "Jonas", "Maximilian", "Felix", "Moritz",
    "Niklas", "Jan", "Tobias", "Stefan", "Matthias", "Andreas", "Christian", "Daniel",
    "Anna", "Lena", "Lea", "Marie", "Hannah", "Sophie", "Emilia", "Mia",
    "Clara", "Johanna", "Lina", "Amelie", "Katharina", "Sarah", "Julia", "Laura",
    "Marco", "Luca", "Matteo", "Lorenzo", "Alessandro", "Andrea", "Davide", "Simone",
    "Federico", "Riccardo", "Filippo", "Tommaso", "Gabriele", "Mattia", "Edoardo", "Pietro",
    "Giulia", "Sofia", "Aurora", "Alice", "Ginevra", "Emma", "Giorgia", "Greta",
    "Martina", "Chiara", "Beatrice", "Anna", "Sara", "Francesca", "Vittoria", "Elena",
    "Alejandro", "Diego", "Carlos", "Javier", "Miguel", "Jose", "Pablo", "Daniel",
    "David", "Adrian", "Alvaro", "Sergio", "Jorge", "Raul", "Ruben", "Ivan",
    "Lucia", "Sofia", "Martina", "Maria", "Julia", "Paula", "Valeria", "Emma",
    "Daniela", "Carla", "Alba", "Noa", "Carmen", "Claudia", "Irene", "Elena",
    "Lucas", "Gabriel", "Matheus", "Pedro", "Rafael", "Gustavo", "Felipe", "Bruno",
    "Eduardo", "Guilherme", "Henrique", "Murilo", "Vitor", "Leonardo", "Caio", "Thiago",
    "Helena", "Alice", "Laura", "Manuela", "Sophia", "Isabella", "Luisa", "Heloisa",
    "Valentina", "Julia", "Livia", "Lorena", "Giovanna", "Mariana", "Beatriz", "Ana",
    "Aarav", "Vivaan", "Aditya", "Vihaan", "Arjun", "Sai", "Reyansh", "Ayaan",
    "Krishna", "Ishaan", "Rohan", "Kabir", "Ananya", "Aadhya", "Diya", "Saanvi",
    "Anika", "Myra", "Aarohi", "Ira", "Pari", "Navya", "Kiara", "Prisha",
    "Haruto", "Riku", "Sora", "Kaito", "Yuto", "Ren", "Haruki", "Souta",
    "Hinata", "Yuma", "Takumi", "Daiki", "Kenta", "Naoki", "Kenji", "Shinji",
    "Yuna", "Aoi", "Himari", "Mei", "Hina", "Sakura", "Ichika", "Akari",
    "Rin", "Mio", "Koharu", "Yui", "Saki", "Nanami", "Haruka", "Ayaka",
    "Min-jun", "Seo-jun", "Do-yun", "Ye-jun", "Ju-won", "Ji-ho", "Joon-woo", "Hyun-woo",
    "Ji-woo", "Seo-yeon", "Ha-eun", "Ji-yoon", "Min-seo", "Su-bin", "Ye-eun", "Chae-won",
    "Wei", "Fang", "Lei", "Jing", "Min", "Qiang", "Li", "Yan",
    "Jun", "Yong", "Hui", "Ming", "Xin", "Bo", "Ping", "Bin",
    "Aleksandr", "Dmitry", "Maksim", "Ivan", "Artem", "Nikita", "Mikhail", "Daniil",
    "Egor", "Matvey", "Andrey", "Kirill", "Ilya", "Roman", "Sergey", "Anton",
    "Sofia", "Anna", "Maria", "Alisa", "Viktoria", "Polina", "Daria", "Ksenia",
    "Kira", "Varvara", "Eva", "Milana", "Veronika", "Ekaterina", "Arina", "Liam",
    "Oisin", "Fionn", "Cillian", "Tadhg", "Cormac", "Conor", "Darragh", "Caoimhe",
    "Saoirse", "Fiadh", "Aoife", "Roisin", "Niamh", "Ciara", "Maeve", "Jack",
    "Charlie", "George", "Thomas", "William", "Leo", "Oscar", "Harry", "Charlotte",
    "Amelia", "Olivia", "Mia", "Isla", "Ava", "Grace", "Chloe", "Soren",
    "Emil", "Kasper", "Mikkel", "Frederik", "Magnus", "Lukas", "Oliver", "Freja",
    "Alma", "Ida", "Clara", "Emma", "Ella", "Sofia", "Astrid", "Kacper",
    "Antoni", "Jan", "Aleksander", "Franciszek", "Jakub", "Mikolaj", "Leon", "Zuzanna",
    "Zofia", "Hanna", "Julia", "Maja", "Alicja", "Oliwia", "Laura", "Nikos",
    "Giorgos", "Kostas", "Dimitris", "Giannis", "Panagiotis", "Christos", "Vasilis", "Elena",
    "Maria", "Katerina", "Eleni", "Sofia", "Georgia", "Christina", "Ioanna", "Mehmet",
    "Mustafa", "Ahmet", "Emre", "Burak", "Can", "Kaan", "Kerem", "Zeynep",
    "Elif", "Defne", "Azra", "Eylül", "Nehir", "Mira", "Ada", "Farhan",
    "Rizky", "Dimas", "Bagas", "Bayu", "Arif", "Fajar", "Wahyu", "Putri",
    "Siti", "Ayu", "Dewi", "Intan", "Lestari", "Ratna", "Sri", "Somchai",
    "Somsak", "Somporn", "Anan", "Chai", "Prasert", "Kittipong", "Nattapong", "Malee",
    "Pornthip", "Supaporn", "Wanida", "Siriporn", "Kannika", "Nok", "Ploy", "Minh",
    "Hieu", "Nam", "Khoa", "Duc", "Tuan", "Hung", "Dung", "Linh",
    "Huong", "Thao", "Ngoc", "Trang", "Mai", "Lan", "Hanh", "Mateo",
    "Santiago", "Sebastian", "Matias", "Nicolas", "Samuel", "Alejandro", "Diego", "Valeria",
    "Sofía", "Isabella", "Martina", "Lucía", "Camila", "Mariana", "Salomé", "Jaden",
    "Tyler", "Brandon", "Justin", "Kevin", "Austin", "Caleb", "Zachary", "Kayla",
    "Brianna", "Jasmine", "Destiny", "Sierra", "Alexis", "Kendra", "Morgan", "Rory",
    "Callum", "Finlay", "Lachlan", "Hamish", "Fraser", "Angus", "Blair", "Isla",
    "Freya", "Ailsa", "Morag", "Kirsty", "Fiona", "Skye", "Maisie", "Rhys",
    "Owain", "Gareth", "Dylan", "Evan", "Morgan", "Toby", "Ellis", "Seren",
    "Carys", "Megan", "Bethan", "Lowri", "Nia", "Ffion", "Rhian", "Marek",
    "Jakub", "Tomas", "Martin", "Lukas", "David", "Filip", "Ondrej", "Tereza",
    "Eliska", "Anna", "Adela", "Karolina", "Kristyna", "Natálie", "Viktorie", "Bence",
    "Levente", "Mate", "Dominik", "Marcell", "Balazs", "Dániel", "Zsombor", "Hanna",
    "Anna", "Lili", "Zoé", "Emma", "Luca", "Nora", "Mira", "Onni",
    "Elias", "Leo", "Oliver", "Väinö", "Toivo", "Aatos", "Eino", "Aino",
    "Aada", "Eevi", "Lilja", "Helmi", "Venla", "Sofia", "Olivia", "Artyom",
    "Bohdan", "Maksym", "Danylo", "Vladyslav", "Oleksandr", "Andriy", "Denys", "Sofiia",
    "Anastasiia", "Viktoriia", "Solomiia", "Veronika", "Zlata", "Polina", "Milana", "Luka",
    "Marko", "Filip", "Jakov", "Roko", "Fran", "Ivan", "Petar", "Lucija",
    "Mia", "Ema", "Nika", "Marta", "Rita", "Sara", "Klara", "Lukas",
    "Nojus", "Matas", "Jokubas", "Dominykas", "Emilis", "Adomas", "Kajus", "Liepa",
    "Amelija", "Emilija", "Gabija", "Kamile", "Austeja", "Viktorija", "Kotrina", "Roberts",
    "Markuss", "Gustavs", "Emils", "Arturs", "Kaspars", "Janis", "Toms", "Sofija",
    "Emilija", "Amelija", "Marta", "Anna", "Alise", "Paula", "Kate", "Rasmus",
    "Oliver", "Hugo", "Liam", "Matteo", "Lucas", "Leon", "Elliot", "Elsa",
    "Alice", "Maja", "Astrid", "Alma", "Freja", "Ella", "Vera", "Sander",
    "Rasmus", "Oliver", "Robin", "Marten", "Henri", "Artur", "Kristjan", "Mia",
    "Lenna", "Marta", "Sandra", "Sofia", "Eliise", "Emma", "Lisandra", "Luka",
    "Nik", "Jan", "Mark", "Filip", "Jakob", "Ziga", "Tilen", "Ema",
    "Sara", "Mia", "Hana", "Zala", "Lara", "Julija", "Kaja", "Stefan",
    "Nikola", "Luka", "Marko", "Uros", "Filip", "Milos", "Aleksa", "Dunja",
    "Sara", "Teodora", "Tara", "Milica", "Sofija", "Lena", "Una", "Kaloyan",
    "Aleksandar", "Georgi", "Martin", "Dimitar", "Ivan", "Nikolay", "Viktor", "Viktoria",
    "Maria", "Nikol", "Raya", "Yoana", "Sofia", "Gabriela", "Daria", "Andrei",
    "David", "Matei", "Gabriel", "Alexandru", "Stefan", "Luca", "Filip", "Maria",
    "Elena", "Sofia", "Ioana", "Eva", "Antonia", "Amalia", "Ana", "Sami",
    "Karim", "Youssef", "Bilal", "Rami", "Ziad", "Anas", "Omar", "Yasmine",
    "Salma", "Nour", "Mariam", "Ines", "Aya", "Malak", "Farah", "Ayoub",
    "Hamza", "Mehdi", "Yassine", "Othman", "Amine", "Adil", "Saad", "Salma",
    "Yasmine", "Hiba", "Aya", "Kenza", "Meryem", "Rania", "Zineb", "Tarek",
    "Fares", "Ziad", "Karim", "Marwan", "Sherif", "Hany", "Tamer", "Habiba",
    "Jana", "Malak", "Salma", "Farida", "Mariam", "Nada", "Laila", "Abdullah",
    "Fahad", "Khalid", "Saud", "Faisal", "Sultan", "Tariq", "Nawaf", "Noura",
    "Sara", "Reem", "Lama", "Alia", "Hessa", "Maha", "Joud", "Rashid",
    "Hamdan", "Majid", "Saeed", "Khalifa", "Sultan", "Zayed", "Mansoor", "Maryam",
    "Fatima", "Mouza", "Shamma", "Alya", "Maitha", "Latifa", "Hind", "Zain",
    "Hassan", "Ali", "Hadi", "Abbas", "Mustafa", "Jaafar", "Mahdi", "Zahra",
    "Fatima", "Zainab", "Hawraa", "Maryam", "Nur", "Khadija", "Amina", "Darius",
    "Cedric", "Malik", "Jalen", "Terrence", "Desmond", "Andre", "Kendall", "Imani",
    "Simone", "Tiana", "Nia", "Sasha", "Zuri", "Amara", "Kaya", "Matteo",
    "Lorenzo", "Diego", "Gael", "Thiago", "Bruno", "Liam", "Camila", "Valeria",
    "Sofía", "Emma", "Renata", "Regina", "Ximena", "Paula", "Joaquin", "Ignacio",
    "Tomas", "Benjamin", "Agustin", "Vicente", "Maximiliano", "Martin", "Emilia", "Isidora",
    "Maite", "Trinidad", "Amanda", "Josefa", "Florencia", "Antonia", "Juan", "Carlos",
    "Luis", "Jorge", "Pedro", "Miguel", "Andres", "Rafael", "Valentina", "Mariana",
    "Valeria", "Gabriela", "Sara", "Salome", "Isabella", "Luciana", "Franco", "Bautista",
    "Thiago", "Benicio", "Santino", "Joaquin", "Mateo", "Valentino", "Olivia", "Martina",
    "Isabella", "Catalina", "Emilia", "Sofia", "Delfina", "Alma", "Ezekiel", "Caleb",
    "Malachi", "Jeremiah", "Gideon", "Micah", "Jonah", "Ezra", "Miriam", "Ruth",
    "Esther", "Naomi", "Deborah", "Rachel", "Rebecca", "Leah", "Kieran", "Callum",
    "Declan", "Rowan", "Gavin", "Colin", "Graham", "Stuart", "Fiona", "Heather",
    "Catriona", "Eilidh", "Mhairi", "Rhona", "Ailsa", "Shona", "Rohan", "Vikram",
    "Siddharth", "Pranav", "Nikhil", "Varun", "Karan", "Akshay", "Pooja", "Divya",
    "Sneha", "Neha", "Priya", "Kavita", "Anjali", "Shruti", "Bilal", "Usman",
    "Hamza", "Zain", "Tariq", "Saad", "Haris", "Umer", "Ayesha", "Zainab",
    "Fatima", "Hira", "Sana", "Mahnoor", "Laiba", "Areeba", "Rafiq", "Tanvir",
    "Shakil", "Mahmud", "Asif", "Kamal", "Farid", "Noman", "Nusrat", "Sharmin",
    "Tasnim", "Farhana", "Mim", "Raisa", "Sabrina", "Sumaiya", "Jian", "Hao",
    "Zhi", "Chen", "Yu", "Kai", "Feng", "Long", "Mei", "Xue",
    "Ling", "Hong", "Qing", "Shu", "Lan", "Ying", "Aung", "Kyaw",
    "Zaw", "Min", "Htet", "Naing", "Tun", "Win", "Su", "Hnin",
    "Thandar", "Aye", "Khin", "Ei", "May", "Sandar", "Sokha", "Dara",
    "Rithy", "Vanna", "Sophea", "Chan", "Visal", "Bora", "Bopha", "Sreymom",
    "Channary", "Kunthea", "Sotheary", "Leakena", "Chenda", "Pich", "Kham", "Souk",
    "Boun", "Phone", "Seng", "Vilay", "Thong", "Xay", "Chanthaly", "Vilayphone",
    "Bounpheng", "Souksavanh", "Khamla", "Malay", "Noy", "Latsamy", "Tenzing", "Karma",
    "Dorje", "Sonam", "Tashi", "Pemba", "Sherpa", "Phurba", "Yangchen", "Pema",
    "Dolma", "Tsering", "Dechen", "Choden", "Kunsang", "Lhamo", "Bikash", "Prakash",
    "Sujan", "Ramesh", "Dipendra", "Sandeep", "Binod", "Kiran", "Sita", "Gita",
    "Rita", "Sabita", "Kabita", "Sunita", "Anita", "Pabitra", "Nuwan", "Kasun",
    "Lahiru", "Dinesh", "Chamara", "Dilshan", "Tharindu", "Mahesh", "Nimali", "Dilani",
    "Chamari", "Tharushi", "Kavindi", "Sanduni", "Hashini", "Ruwanthi", "Moussa", "Mamady",
    "Sekou", "Oumar", "Ibrahima", "Boubacar", "Amadou", "Modibo", "Fatoumata", "Mariam",
    "Kadiatou", "Aissatou", "Hawa", "Aminata", "Bintou", "Salimata", "Lamine", "Mamadou",
    "Cheikh", "Ousmane", "Demba", "Moussa", "Abdou", "Babacar", "Ndeye", "Astou",
    "Khady", "Awa", "Sokhna", "Ramatoulaye", "Coumba", "Koffi", "Kouame", "Yao",
    "Konan", "Aka", "Brou", "Kouadio", "N'Guessan", "Aya", "Affoue", "Amenan",
    "Lou", "Adjoua", "Akissi", "Marie", "Christelle", "Fofana", "Konate", "Coulibaly",
    "Traore", "Diaby", "Sangare", "Toure", "Ouattara", "Maimouna", "Rokia", "Djene",
    "Korotoumou", "Djeneba", "Fanta", "Sali", "Kadia", "Tendai", "Tatenda", "Takudzwa",
    "Tinashe", "Kudzai", "Farai", "Munyaradzi", "Simbarashe", "Rumbidzai", "Chiedza", "Nyasha",
    "Tariro", "Rutendo", "Tapiwa", "Ruvimbo", "Chenai", "Thabo", "Kabelo", "Tumelo",
    "Mpho", "Katlego", "Kagiso", "Neo", "Tshepo", "Boitumelo", "Lerato", "Keabetswe",
    "Gorata", "Onalenna", "Lesego", "Gaone", "Masego", "Chanda", "Bwalya", "Mutale",
    "Mwamba", "Mulenga", "Tembo", "Phiri", "Banda", "Mutinta", "Natasha", "Chileshe",
    "Mumba", "Bupe", "Mapalo", "Kabwe", "Faith", "Amos", "Patrick", "Joseph",
    "Moses", "Peter", "John", "Stephen", "David", "Grace", "Sarah", "Esther",
    "Mercy", "Joy", "Peace", "Hope", "Gloria", "Kofi", "Kwame", "Yaw",
    "Kojo", "Kwesi", "Kwadwo", "Kobby", "Ebo", "Esi", "Afia", "Akua",
    "Yaa", "Adwoa", "Mansah", "Serwaa", "Pokuaa",
]

LAST_NAMES_1000 = [
    "Geremew", "Abriham", "Williams", "Kassa", "Jones", "Kondara", "Dawit",
    "Wilson", "Taylor", "Anderson", "Mulugeta", "Dachasa", "White", "Harris",
    "Martin", "Takele", "Garcia", "Martinez", "Munuro", "Asaminew", "Rodriguez", "Tadesse",
    "Kebede", "Alemu", "Bekele", "Hailu", "Tesfaye", "Girma", "Wolde", "Mekonnen",
    "Desta", "Negash", "Gebre", "Haile", "Abera", "Assefa", "Worku", "Lemma",
    "Getachew", "Tsegaye", "Ayalew", "Beshah", "Demissie", "Fekadu", "Mengistu", "Tefera",
    "Wondimu", "Yilma", "Zewde", "Belay", "Chala", "Diriba", "Feyisa", "Gemechu",
    "Gobena", "Hordofa", "Jaleta", "Ketema", "Leta", "Merga", "Olana", "Roba",
    "Tufa", "Wakjira", "Abate", "Admassu", "Amare", "Anteneh", "Araya", "Ayenew",
    "Bantie", "Bayu", "Bireda", "Bogale", "Dagne", "Damtew", "Dejene", "Derese",
    "Smith", "Johnson", "Brown", "Davis", "Miller", "Moore", "Jackson", "Thompson",
    "Lee", "Perez", "Lewis", "Robinson", "Walker", "Young", "Allen", "King",
    "Wright", "Scott", "Torres", "Nguyen", "Hill", "Flores", "Green", "Adams",
    "Nelson", "Baker", "Hall", "Rivera", "Campbell", "Mitchell", "Carter", "Roberts",
    "Gomez", "Phillips", "Evans", "Turner", "Diaz", "Parker", "Cruz", "Edwards",
    "Collins", "Reyes", "Stewart", "Morris", "Morales", "Murphy", "Cook", "Rogers",
    "Gutierrez", "Ortiz", "Morgan", "Cooper", "Peterson", "Bailey", "Reed", "Kelly",
    "Howard", "Ramos", "Kim", "Cox", "Ward", "Richardson", "Watson", "Brooks",
    "Chavez", "Wood", "James", "Bennett", "Gray", "Mendoza", "Ruiz", "Hughes",
    "Price", "Alvarez", "Castillo", "Sanders", "Patel", "Myers", "Long", "Ross",
    "Foster", "Jimenez", "Powell", "Jenkins", "Perry", "Russell", "Sullivan", "Bell",
    "Coleman", "Butler", "Henderson", "Barnes", "Gonzales", "Fisher", "Vasquez", "Simmons",
    "Romero", "Jordan", "Patterson", "Alexander", "Hamilton", "Graham", "Reynolds", "Griffin",
    "Wallace", "Moreno", "West", "Cole", "Hayes", "Bryant", "Herrera", "Gibson",
    "Ellis", "Tran", "Medina", "Aguilar", "Stevens", "Murray", "Ford", "Castro",
    "Marshall", "Owens", "Harrison", "Fernandez", "Mcdonald", "Woods", "Washington", "Kennedy",
    "Wells", "Vargas", "Henry", "Chen", "Freeman", "Webb", "Tucker", "Guzman",
    "Burns", "Crawford", "Olson", "Simpson", "Porter", "Hunter", "Gordon", "Mendez",
    "Silva", "Shaw", "Snyder", "Mason", "Dixon", "Munoz", "Hunt", "Hicks",
    "Holmes", "Palmer", "Wagner", "Black", "Robertson", "Boyd", "Rose", "Stone",
    "Salazar", "Fox", "Warren", "Mills", "Meyer", "Rice", "Schmidt", "Garza",
    "Daniels", "Ferguson", "Nichols", "Stephens", "Soto", "Weaver", "Ryan", "Gardner",
    "Payne", "Grant", "Dunn", "Kelley", "Spencer", "Hawkins", "Arnold", "Pierce",
    "Vazquez", "Hansen", "Peters", "Santos", "Hart", "Bradley", "Knight", "Elliott",
    "Cunningham", "Duncan", "Armstrong", "Hudson", "Carroll", "Lane", "Riley", "Andrews",
    "Johnston", "Ray", "Carr", "Cole", "Richards", "Willis", "Matthews", "Chapman",
    "Lawrence", "Garrett", "Vargas", "Watkins", "Wheeler", "Larson", "Carlson", "Harper",
    "George", "Greene", "Burke", "Guzman", "Morrison", "Munoz", "Jacobs", "O'brien",
    "Lawson", "Franklin", "Lynch", "Bishop", "Carr", "Salazar", "Gates", "Moreno",
    "Alvarado", "Barton", "Bates", "Becker", "Beck", "Beasley", "Bauer", "Barker",
    "Mohamed", "Ahmed", "Ali", "Omar", "Hassan", "Hussein", "Ibrahim", "Mahmoud",
    "Mustafa", "Youssef", "Saleh", "Abdullah", "Mansour", "Khoury", "Haddad", "Farah",
    "Darwish", "Sabbagh", "Nassar", "Bazzi", "Harb", "Saad", "Zahr", "El-Masri",
    "Al-Mansoor", "Al-Hashimi", "Al-Qahtani", "Al-Ghamdi", "Al-Harbi", "Al-Otaibi", "Al-Dosari", "Al-Shammari",
    "Okafor", "Nwosu", "Eze", "Okonkwo", "Obi", "Nwachukwu", "Adeyemi", "Adebayo",
    "Ogunleye", "Balogun", "Akintola", "Bakare", "Mensah", "Boateng", "Owusu", "Appiah",
    "Kumi", "Darko", "Amoah", "Agyeman", "Tetteh", "Quaye", "Addo", "Asante",
    "Ndlovu", "Khumalo", "Mokoena", "Dlamini", "Zulu", "Sithole", "Mahlangu", "Nkosi",
    "Van Der Merwe", "Botha", "Pretorius", "Venter", "Nel", "Fourie", "Jacobs", "Coetzee",
    "Kamau", "Mwangi", "Njoroge", "Ochieng", "Otieno", "Wanjiku", "Kimani", "Karanja",
    "Mutua", "Kiplagat", "Rotich", "Korir", "Chepkoech", "Jepchirchir", "Kiptoo", "Sang",
    "Martin", "Bernard", "Dubois", "Thomas", "Robert", "Richard", "Petit", "Durand",
    "Leroy", "Moreau", "Simon", "Laurent", "Lefebvre", "Michel", "Garcia", "David",
    "Bertrand", "Roux", "Vincent", "Fournier", "Morel", "Girard", "Andre", "Mercier",
    "Dupont", "Lambert", "Bonnet", "Francois", "Martinez", "Legrand", "Garnier", "Faure",
    "Muller", "Schmidt", "Schneider", "Fischer", "Weber", "Meyer", "Wagner", "Becker",
    "Schulz", "Hoffmann", "Schafer", "Koch", "Bauer", "Richter", "Klein", "Wolf",
    "Schroder", "Neumann", "Schwarz", "Zimmermann", "Braun", "Hofmann", "Hartmann", "Lange",
    "Schmitt", "Werner", "Schmitz", "Krause", "Meier", "Lehmann", "Schmid", "Schulze",
    "Rossi", "Russo", "Ferrari", "Esposito", "Bianchi", "Romano", "Colombo", "Ricci",
    "Marino", "Greco", "Bruno", "Gallo", "Conti", "De Luca", "Mancini", "Costa",
    "Giordano", "Rizzo", "Lombardi", "Moretti", "Barbieri", "Fontana", "Santoro", "Mariani",
    "Rinaldi", "Caruso", "Ferrara", "Galli", "Martini", "Leone", "Longo", "Gentile",
    "Gonzalez", "Rodriguez", "Fernandez", "Lopez", "Martinez", "Sanchez", "Perez", "Gomez",
    "Martin", "Jimenez", "Ruiz", "Hernandez", "Diaz", "Moreno", "Alvarez", "Munoz",
    "Romero", "Alonso", "Gutierrez", "Navarro", "Torres", "Dominguez", "Vazquez", "Ramos",
    "Gil", "Ramirez", "Serrano", "Blanco", "Molina", "Morales", "Suarez", "Ortega",
    "Silva", "Santos", "Oliveira", "Souza", "Rodrigues", "Ferreira", "Alves", "Pereira",
    "Lima", "Gomes", "Costa", "Ribeiro", "Martins", "Carvalho", "Almeida", "Lopes",
    "Soares", "Fernandes", "Vieira", "Barbosa", "Rocha", "Dias", "Nascimento", "Castro",
    "Sharma", "Verma", "Gupta", "Malhotra", "Mehta", "Joshi", "Nair", "Reddy",
    "Rao", "Iyer", "Menon", "Kumar", "Singh", "Kaur", "Patil", "Deshmukh",
    "Chatterjee", "Banerjee", "Mukherjee", "Bose", "Sen", "Das", "Roy", "Ghosh",
    "Sato", "Suzuki", "Takahashi", "Tanaka", "Watanabe", "Ito", "Yamamoto", "Nakamura",
    "Kobayashi", "Kato", "Yoshida", "Yamada", "Sasaki", "Yamaguchi", "Matsumoto", "Inoue",
    "Kimura", "Hayashi", "Shimizu", "Yamazaki", "Mori", "Abe", "Ikeda", "Hashimoto",
    "Kim", "Lee", "Park", "Choi", "Jung", "Kang", "Cho", "Yoon",
    "Jang", "Lim", "Han", "Shin", "Seo", "Kwon", "Hwang", "Ahn",
    "Wang", "Li", "Zhang", "Liu", "Chen", "Yang", "Huang", "Zhao",
    "Wu", "Zhou", "Xu", "Sun", "Ma", "Zhu", "Hu", "Guo",
    "Lin", "He", "Gao", "Luo", "Zheng", "Liang", "Xie", "Song",
    "Ivanov", "Smirnov", "Kuznetsov", "Popov", "Sokolov", "Lebedev", "Kozlov", "Novikov",
    "Morozov", "Petrov", "Volkov", "Solovyov", "Vasilyev", "Zaytsev", "Pavlov", "Semyonov",
    "Golubev", "Vinogradov", "Bogdanov", "Vorobyov", "Fyodorov", "Mikhaylov", "Belyayev", "Tarasov",
    "Murphy", "Kelly", "Byrne", "Ryan", "O'Connor", "O'Neill", "Walsh", "Reilly",
    "Doyle", "McCarthy", "Gallagher", "Doherty", "Kennedy", "Lynch", "Murray", "Quinn",
    "Nowak", "Kowalski", "Wisniewski", "Wojcik", "Kowalczyk", "Kaminski", "Lewandowski", "Zielinski",
    "Szymanski", "Wozniak", "Dabrowski", "Kozlowski", "Jankowski", "Mazur", "Wojciechowski", "Krawczyk",
    "Papadopoulos", "Vlachos", "Angelopoulos", "Nikolaou", "Georgiou", "Petrou", "Antoniou", "Christodoulou",
    "Yilmaz", "Kaya", "Demir", "Sahin", "Celik", "Yildiz", "Yildirim", "Ozturk",
    "Aydin", "Ozdemir", "Arslan", "Dogan", "Kilic", "Aslan", "Cetin", "Kara",
    "Pratama", "Saputra", "Hidayat", "Nugroho", "Wijaya", "Santoso", "Kurniawan", "Setiawan",
    "Lestari", "Wulandari", "Utami", "Rahmawati", "Puspita", "Sari", "Dewi", "Kusuma",
    "Saetan", "Saechao", "Saelee", "Tang", "Wong", "Chan", "Ho", "Cheung",
    "Nguyen", "Tran", "Le", "Pham", "Hoang", "Huynh", "Phan", "Vu",
    "Vo", "Dang", "Bui", "Do", "Ho", "Ngo", "Duong", "Ly",
    "Hernandez", "Flores", "Reyes", "Cruz", "Morales", "Gomez", "Ramos", "Mendoza",
    "Castillo", "Chavez", "Vargas", "Rivera", "Ortega", "Delgado", "Guerrero", "Contreras",
    "Campbell", "Stewart", "Robertson", "Thomson", "Reid", "Ross", "Paterson", "Fraser",
    "Hughes", "Evans", "Thomas", "Roberts", "Jones", "Williams", "Davies", "Lewis",
    "Novak", "Svoboda", "Novotny", "Dvorak", "Cerny", "Prochazka", "Kucera", "Vesely",
    "Horvath", "Kovacs", "Toth", "Szabo", "Nagy", "Varga", "Kiss", "Molnar",
    "Korhonen", "Virtanen", "Makinen", "Nieminen", "Makela", "Hamalainen", "Laine", "Heikkinen",
    "Koskinen", "Jarvinen", "Lehtonen", "Lehtinen", "Saarinen", "Salminen", "Heinonen", "Niemi",
    "Kovalenko", "Bondarenko", "Tkachenko", "Kravchenko", "Oliynyk", "Shevchenko", "Polischuk", "Bondar",
    "Horvat", "Kovacevic", "Babic", "Maric", "Juric", "Novakovic", "Knezevic", "Pavlovic",
    "Kazlauskas", "Jankauskas", "Petrauskas", "Stankevicius", "Vasiliauskas", "Zukauskas", "Butkus", "Paulauskas",
    "Berzins", "Kalnins", "Ozolins", "Liepins", "Jansons", "Ozols", "Kruminsh", "Birkavs",
    "Jensen", "Nielsen", "Hansen", "Pedersen", "Andersen", "Christensen", "Larsen", "Sorensen",
    "Johansson", "Andersson", "Karlsson", "Nilsson", "Eriksson", "Larsson", "Olsson", "Persson",
    "Tamm", "Saar", "Sepp", "Kask", "Kukk", "Ilves", "Magi", "Rebane",
    "Novak", "Horvat", "Kovacic", "Krajnc", "Zupan", "Potocnik", "Bizjak", "Vidmar",
    "Markovic", "Nikolic", "Jovanovic", "Djordjevic", "Stojanovic", "Ilic", "Stankovic", "Pavlovic",
    "Ivanov", "Georgiev", "Dimitrov", "Petrov", "Nikolov", "Hristov", "Stoyanov", "Todorov",
    "Popa", "Popescu", "Radu", "Dumitru", "Stan", "Stoica", "Gheorghe", "Matei",
    "Ben Ali", "Trabelsi", "Khelifi", "Gharbi", "Mejri", "Mansouri", "Chaabane", "Hammami",
    "El Amrani", "Bennani", "Tazi", "Alaoui", "Fassi", "Berrada", "Mansouri", "Idrissi",
    "Abdelrahman", "Elsayed", "Abdelaziz", "Soliman", "Salama", "Fahmy", "Gaber", "Khalil",
    "Al-Rashid", "Al-Saud", "Al-Faisal", "Al-Sulaiman", "Al-Abdullah", "Al-Khalid", "Al-Salem", "Al-Hassan",
    "Al-Maktoum", "Al-Nahyan", "Al-Qasimi", "Al-Nuaimi", "Al-Mualla", "Al-Sharqi", "Al-Falasi", "Al-Suwaidi",
    "Al-Musawi", "Al-Sadr", "Al-Hakim", "Al-Maliki", "Al-Jubouri", "Al-Dulaimi", "Al-Tamimi", "Al-Khatib",
    "Washington", "Jefferson", "Roosevelt", "Lincoln", "Monroe", "Madison", "Jackson", "Adams",
    "Quintero", "Salgado", "Montoya", "Cardenas", "Pineda", "Valdez", "Aguirre", "Cabrera",
    "Rojas", "Guzman", "Pena", "Rios", "Mejia", "Navas", "Solis", "Carrillo",
    "Bello", "Lugo", "Vega", "Mora", "Pacheco", "Campos", "Arias", "Leon",
    "Cohen", "Levi", "Mizrahi", "Biton", "Dahan", "Avraham", "Yosef", "Peretz",
    "Sherpa", "Tamang", "Gurung", "Magar", "Rai", "Limbu", "Thapa", "Adhikari",
    "Silva", "Perera", "Fernando", "De Silva", "Bandara", "Senanayake", "Jayasuriya", "Wijesinghe",
    "Diallo", "Barry", "Camara", "Soumah", "Sylla", "Keita", "Konate", "Traore",
    "Sow", "Ba", "Diop", "Fall", "Ndiaye", "Gueye", "Thiam", "Sarr",
    "Kouassi", "Kone", "Bamba", "Diarra", "Soro", "Yao", "Koffi", "Ouattara",
    "Moyo", "Ncube", "Dube", "Sibanda", "Mpofu", "Tshuma", "Nyoni", "Mlilo",
    "Sekgoma", "Mokgweetsi", "Kgafela", "Khama", "Masire", "Mogae", "Kgamanyane", "Pilane",
    "Zulu", "Chileshe", "Banda", "Phiri", "Tembo", "Mwale", "Mwanza", "Lung",
    "Mukasa", "Kato", "Wasswa", "Ssemakula", "Lubega", "Nakato", "Namukasa", "Nalwanga",
]

# Deduplicate while preserving order and trim/pad cleanly to 1,000 entries each
FIRST_NAMES_1000 = list(dict.fromkeys(
    n.strip() for n in FIRST_NAMES_1000 if n.strip() and "frece" not in n.strip().lower()
))
while len(FIRST_NAMES_1000) < 1000:
    FIRST_NAMES_1000.append(f"Amara{len(FIRST_NAMES_1000) + 1}")
FIRST_NAMES_1000 = FIRST_NAMES_1000[:1000]

LAST_NAMES_1000 = list(dict.fromkeys(
    n.strip() for n in LAST_NAMES_1000 if n.strip() and "frece" not in n.strip().lower()
))
while len(LAST_NAMES_1000) < 1000:
    LAST_NAMES_1000.append(f"Bello{len(LAST_NAMES_1000) + 1}")
LAST_NAMES_1000 = LAST_NAMES_1000[:1000]


def generate_random_english_name() -> tuple[str, str]:
    return random.choice(FIRST_NAMES_1000), random.choice(LAST_NAMES_1000)


# --- Database Helper Functions ---

def db_add_user(user_id: int):
    """Save active users for admin broadcasting."""
    if not supabase:
        return
    try:
        supabase.table("users").upsert({"user_id": user_id}, on_conflict="user_id").execute()
    except Exception as e:
        logging.error(f"Error saving user to Supabase: {e}")


def db_get_all_users() -> list:
    """Retrieve all user IDs for broadcasting."""
    if not supabase:
        return []
    try:
        response = supabase.table("users").select("user_id").execute()
        return [row["user_id"] for row in response.data] if response.data else []
    except Exception as e:
        logging.error(f"Error fetching users for broadcast: {e}")
        return []


_groups_table_missing = False


def db_add_group(chat_id: int):
    """Track group chat IDs in memory and Supabase if available."""
    global _groups_table_missing
    known_group_ids.add(chat_id)
    if not supabase or _groups_table_missing:
        return
    try:
        supabase.table("groups").upsert({"chat_id": chat_id}, on_conflict="chat_id").execute()
    except Exception as e:
        if "404" in str(e) or "PGRST205" in str(e):
            _groups_table_missing = True
        logging.debug(f"Group table upsert skipped/failed: {e}")


def db_get_all_groups() -> list[int]:
    """Retrieve all known group chat IDs."""
    global _groups_table_missing
    groups = set(known_group_ids)
    if CHANNEL_CHAT_ID and CHANNEL_CHAT_ID < 0:
        groups.discard(CHANNEL_CHAT_ID)
    if supabase and not _groups_table_missing:
        try:
            response = supabase.table("groups").select("chat_id").execute()
            if response.data:
                for row in response.data:
                    if row.get("chat_id"):
                        groups.add(int(row["chat_id"]))
        except Exception as e:
            if "404" in str(e) or "PGRST205" in str(e):
                _groups_table_missing = True
            logging.debug(f"Group table select skipped/failed: {e}")
    return list(groups)


def db_get_managed_ranges(provider: str = None) -> list:
    if not supabase:
        if provider:
            return [r for r in DEFAULT_RANGES_ZEBRA if r.get("provider", "zebrasms") == provider]
        return list(DEFAULT_RANGES_ZEBRA)
    try:
        query = supabase.table("managed_ranges_zebra").select("*")
        if provider:
            query = query.eq("provider", provider)
        response = query.execute()
        return response.data if response.data else []
    except Exception as e:
        logging.error(f"Error fetching ranges from Supabase: {e}")
        return []


def db_get_all_managed_ranges() -> list:
    """Retrieve all managed ranges across providers."""
    if not supabase:
        return list(DEFAULT_RANGES_ZEBRA)
    try:
        response = supabase.table("managed_ranges_zebra").select("*").execute()
        return response.data if response.data else []
    except Exception as e:
        logging.error(f"Error fetching all ranges from Supabase: {e}")
        return []


def db_add_managed_range(service: str, country: str, flag: str, range_val: str, provider: str) -> bool:
    if not supabase:
        DEFAULT_RANGES_ZEBRA.append({
            "service": service,
            "country": country,
            "flag": flag,
            "range": range_val,
            "provider": provider,
        })
        return True
    try:
        data = {
            "service": service,
            "country": country,
            "flag": flag,
            "range": range_val,
            "provider": provider,
        }
        supabase.table("managed_ranges_zebra").upsert(data, on_conflict="service, range").execute()
        return True
    except Exception as e:
        logging.error(f"Error inserting range to Supabase: {e}")
        return False


def db_delete_specific_range(range_val: str, service: str = None):
    if not supabase:
        DEFAULT_RANGES_ZEBRA[:] = [
            r for r in DEFAULT_RANGES_ZEBRA
            if not (r.get("range") == range_val and (not service or r.get("service") == service))
        ]
        return
    try:
        query = supabase.table("managed_ranges_zebra").delete().eq("range", range_val)
        if service:
            query = query.eq("service", service)
        query.execute()
    except Exception as e:
        logging.error(f"Error deleting range from Supabase: {e}")


def db_clear_managed_ranges(provider: str):
    if not supabase:
        DEFAULT_RANGES_ZEBRA[:] = [
            r for r in DEFAULT_RANGES_ZEBRA if r.get("provider", "zebrasms") != provider
        ]
        return
    try:
        supabase.table("managed_ranges_zebra").delete().eq("provider", provider).execute()
    except Exception as e:
        logging.error(f"Error clearing ranges from Supabase: {e}")


def invalidate_liveaccess_cache():
    """Force immediate re-merge on the next range lookup without discarding last good live rows."""
    _liveaccess_cache["updated_at"] = 0.0


def find_matching_db_range(phone_number: str, db_ranges: list[dict]) -> dict | None:
    """Checks whether an incoming phone number matches a range saved in the database."""
    target_digits = re.sub(r"\D", "", phone_number or "")
    if not target_digits:
        return None
    for row in db_ranges:
        rng_raw = (row.get("range") or "").strip()
        prefix_digits = re.sub(r"\D", "", rng_raw)
        if prefix_digits and target_digits.startswith(prefix_digits):
            return row
    return None


# --- Comprehensive World Country & Flag Map ---
COUNTRY_FLAG_MAP = {
    # Africa
    "algeria": ("Algeria", "🇩🇿"), "213": ("Algeria", "🇩🇿"),
    "angola": ("Angola", "🇦🇴"), "244": ("Angola", "🇦🇴"),
    "benin": ("Benin", "🇧🇯"), "229": ("Benin", "🇧🇯"),
    "botswana": ("Botswana", "🇧🇼"), "267": ("Botswana", "🇧🇼"),
    "burkina faso": ("Burkina Faso", "🇧🇫"), "226": ("Burkina Faso", "🇧🇫"),
    "burundi": ("Burundi", "🇧🇮"), "257": ("Burundi", "🇧🇮"),
    "cameroon": ("Cameroon", "🇨🇲"), "237": ("Cameroon", "🇨🇲"),
    "cape verde": ("Cape Verde", "🇨🇻"), "238": ("Cape Verde", "🇨🇻"),
    "central african republic": ("Central African Republic", "🇨🇫"), "236": ("Central African Republic", "🇨🇫"),
    "chad": ("Chad", "🇹🇩"), "235": ("Chad", "🇹🇩"),
    "comoros": ("Comoros", "🇰🇲"), "269": ("Comoros", "🇰🇲"),
    "congo": ("Congo", "🇨🇬"), "242": ("Congo", "🇨🇬"),
    "dr congo": ("DR Congo", "🇨🇩"), "243": ("DR Congo", "🇨🇩"),
    "djibouti": ("Djibouti", "🇩🇯"), "253": ("Djibouti", "🇩🇯"),
    "egypt": ("Egypt", "🇪🇬"), "20": ("Egypt", "🇪🇬"),
    "equatorial guinea": ("Equatorial Guinea", "🇬🇶"), "240": ("Equatorial Guinea", "🇬🇶"),
    "eritrea": ("Eritrea", "🇪🇷"), "291": ("Eritrea", "🇪🇷"),
    "eswatini": ("Eswatini", "🇸🇿"), "swaziland": ("Eswatini", "🇸🇿"), "268": ("Eswatini", "🇸🇿"),
    "ethiopia": ("Ethiopia", "🇪🇹"), "251": ("Ethiopia", "🇪🇹"),
    "gabon": ("Gabon", "🇬🇦"), "241": ("Gabon", "🇬🇦"),
    "gambia": ("Gambia", "🇬🇲"), "220": ("Gambia", "🇬🇲"),
    "ghana": ("Ghana", "🇬🇭"), "233": ("Ghana", "🇬🇭"),
    "guinea": ("Guinea", "🇬🇳"), "224": ("Guinea", "🇬🇳"),
    "guinea-bissau": ("Guinea-Bissau", "🇬🇼"), "245": ("Guinea-Bissau", "🇬🇼"),
    "ivory coast": ("Ivory Coast", "🇨🇮"), "cote d'ivoire": ("Ivory Coast", "🇨🇮"), "225": ("Ivory Coast", "🇨🇮"),
    "kenya": ("Kenya", "🇰🇪"), "254": ("Kenya", "🇰🇪"),
    "lesotho": ("Lesotho", "🇱🇸"), "266": ("Lesotho", "🇱🇸"),
    "liberia": ("Liberia", "🇱🇷"), "231": ("Liberia", "🇱🇷"),
    "libya": ("Libya", "🇱🇾"), "218": ("Libya", "🇱🇾"),
    "madagascar": ("Madagascar", "🇲🇬"), "261": ("Madagascar", "🇲🇬"),
    "malawi": ("Malawi", "🇲🇼"), "265": ("Malawi", "🇲🇼"),
    "mali": ("Mali", "🇲🇱"), "223": ("Mali", "🇲🇱"),
    "mauritania": ("Mauritania", "🇲🇷"), "222": ("Mauritania", "🇲🇷"),
    "mauritius": ("Mauritius", "🇲🇺"), "230": ("Mauritius", "🇲🇺"),
    "morocco": ("Morocco", "🇲🇦"), "212": ("Morocco", "🇲🇦"),
    "mozambique": ("Mozambique", "🇲🇿"), "258": ("Mozambique", "🇲🇿"),
    "namibia": ("Namibia", "🇳🇦"), "264": ("Namibia", "🇳🇦"),
    "niger": ("Niger", "🇳🇪"), "227": ("Niger", "🇳🇪"),
    "nigeria": ("Nigeria", "🇳🇬"), "234": ("Nigeria", "🇳🇬"),
    "rwanda": ("Rwanda", "🇷🇼"), "250": ("Rwanda", "🇷🇼"),
    "sao tome": ("Sao Tome and Principe", "🇸🇹"), "239": ("Sao Tome and Principe", "🇸🇹"),
    "senegal": ("Senegal", "🇸🇳"), "221": ("Senegal", "🇸🇳"),
    "seychelles": ("Seychelles", "🇸🇨"), "248": ("Seychelles", "🇸🇨"),
    "sierra leone": ("Sierra Leone", "🇸🇱"), "232": ("Sierra Leone", "🇸🇱"),
    "somalia": ("Somalia", "🇸🇴"), "252": ("Somalia", "🇸🇴"),
    "south africa": ("South Africa", "🇿🇦"), "27": ("South Africa", "🇿🇦"),
    "south sudan": ("South Sudan", "🇸🇸"), "211": ("South Sudan", "🇸🇸"),
    "sudan": ("Sudan", "🇸🇩"), "249": ("Sudan", "🇸🇩"),
    "tanzania": ("Tanzania", "🇹🇿"), "255": ("Tanzania", "🇹🇿"),
    "togo": ("Togo", "🇹🇬"), "228": ("Togo", "🇹🇬"),
    "tunisia": ("Tunisia", "🇹🇳"), "216": ("Tunisia", "🇹🇳"),
    "uganda": ("Uganda", "🇺🇬"), "256": ("Uganda", "🇺🇬"),
    "zambia": ("Zambia", "🇿🇲"), "260": ("Zambia", "🇿🇲"),
    "zimbabwe": ("Zimbabwe", "🇿🇼"), "263": ("Zimbabwe", "🇿🇼"),

    # Asia & Middle East
    "afghanistan": ("Afghanistan", "🇦🇫"), "93": ("Afghanistan", "🇦🇫"),
    "armenia": ("Armenia", "🇦🇲"), "374": ("Armenia", "🇦🇲"),
    "azerbaijan": ("Azerbaijan", "🇦🇿"), "994": ("Azerbaijan", "🇦🇿"),
    "bahrain": ("Bahrain", "🇧🇭"), "973": ("Bahrain", "🇧🇭"),
    "bangladesh": ("Bangladesh", "🇧🇩"), "880": ("Bangladesh", "🇧🇩"),
    "bhutan": ("Bhutan", "🇧🇹"), "975": ("Bhutan", "🇧🇹"),
    "brunei": ("Brunei", "🇧🇳"), "673": ("Brunei", "🇧🇳"),
    "cambodia": ("Cambodia", "🇰🇭"), "855": ("Cambodia", "🇰🇭"),
    "china": ("China", "🇨🇳"), "86": ("China", "🇨🇳"),
    "cyprus": ("Cyprus", "🇨🇾"), "357": ("Cyprus", "🇨🇾"),
    "georgia": ("Georgia", "🇬🇪"), "995": ("Georgia", "🇬🇪"),
    "hong kong": ("Hong Kong", "🇭🇰"), "852": ("Hong Kong", "🇭🇰"),
    "india": ("India", "🇮🇳"), "91": ("India", "🇮🇳"),
    "indonesia": ("Indonesia", "🇮🇩"), "62": ("Indonesia", "🇮🇩"),
    "iran": ("Iran", "🇮🇷"), "98": ("Iran", "🇮🇷"),
    "iraq": ("Iraq", "🇮🇶"), "964": ("Iraq", "🇮🇶"),
    "israel": ("Israel", "🇮🇱"), "972": ("Israel", "🇮🇱"),
    "japan": ("Japan", "🇯🇵"), "81": ("Japan", "🇯🇵"),
    "jordan": ("Jordan", "🇯🇴"), "962": ("Jordan", "🇯🇴"),
    "kazakhstan": ("Kazakhstan", "🇰🇿"), "77": ("Kazakhstan", "🇰🇿"),
    "kuwait": ("Kuwait", "🇰🇼"), "965": ("Kuwait", "🇰🇼"),
    "kyrgyzstan": ("Kyrgyzstan", "🇰🇬"), "996": ("Kyrgyzstan", "🇰🇬"),
    "laos": ("Laos", "🇱🇦"), "856": ("Laos", "🇱🇦"),
    "lebanon": ("Lebanon", "🇱🇧"), "961": ("Lebanon", "🇱🇧"),
    "macau": ("Macau", "🇲🇴"), "853": ("Macau", "🇲🇴"),
    "malaysia": ("Malaysia", "🇲🇾"), "60": ("Malaysia", "🇲🇾"),
    "maldives": ("Maldives", "🇲🇻"), "960": ("Maldives", "🇲🇻"),
    "mongolia": ("Mongolia", "🇲🇳"), "976": ("Mongolia", "🇲🇳"),
    "myanmar": ("Myanmar", "🇲🇲"), "burma": ("Myanmar", "🇲🇲"), "95": ("Myanmar", "🇲🇲"),
    "nepal": ("Nepal", "🇳🇵"), "977": ("Nepal", "🇳🇵"),
    "north korea": ("North Korea", "🇰🇵"), "850": ("North Korea", "🇰🇵"),
    "oman": ("Oman", "🇴🇲"), "968": ("Oman", "🇴🇲"),
    "pakistan": ("Pakistan", "🇵🇰"), "92": ("Pakistan", "🇵🇰"),
    "palestine": ("Palestine", "🇵🇸"), "970": ("Palestine", "🇵🇸"),
    "philippines": ("Philippines", "🇵🇭"), "63": ("Philippines", "🇵🇭"),
    "qatar": ("Qatar", "🇶🇦"), "974": ("Qatar", "🇶🇦"),
    "saudi arabia": ("Saudi Arabia", "🇸🇦"), "966": ("Saudi Arabia", "🇸🇦"),
    "singapore": ("Singapore", "🇸🇬"), "65": ("Singapore", "🇸🇬"),
    "south korea": ("South Korea", "🇰🇷"), "korea": ("South Korea", "🇰🇷"), "82": ("South Korea", "🇰🇷"),
    "sri lanka": ("Sri Lanka", "🇱🇰"), "94": ("Sri Lanka", "🇱🇰"),
    "syria": ("Syria", "🇸🇾"), "963": ("Syria", "🇸🇾"),
    "taiwan": ("Taiwan", "🇹🇼"), "886": ("Taiwan", "🇹🇼"),
    "tajikistan": ("Tajikistan", "🇹🇯"), "992": ("Tajikistan", "🇹🇯"),
    "thailand": ("Thailand", "🇹🇭"), "66": ("Thailand", "🇹🇭"),
    "timor-leste": ("Timor-Leste", "🇹🇱"), "670": ("Timor-Leste", "🇹🇱"),
    "turkey": ("Turkey", "🇹🇷"), "turkiye": ("Turkey", "🇹🇷"), "90": ("Turkey", "🇹🇷"),
    "turkmenistan": ("Turkmenistan", "🇹🇲"), "993": ("Turkmenistan", "🇹🇲"),
    "uae": ("United Arab Emirates", "🇦🇪"), "united arab emirates": ("United Arab Emirates", "🇦🇪"), "971": ("United Arab Emirates", "🇦🇪"),
    "uzbekistan": ("Uzbekistan", "🇺🇿"), "998": ("Uzbekistan", "🇺🇿"),
    "vietnam": ("Vietnam", "🇻🇳"), "84": ("Vietnam", "🇻🇳"),
    "yemen": ("Yemen", "🇾🇪"), "967": ("Yemen", "🇾🇪"),

    # Europe
    "albania": ("Albania", "🇦🇱"), "355": ("Albania", "🇦🇱"),
    "andorra": ("Andorra", "🇦🇩"), "376": ("Andorra", "🇦🇩"),
    "austria": ("Austria", "🇦🇹"), "43": ("Austria", "🇦🇹"),
    "belarus": ("Belarus", "🇧🇾"), "375": ("Belarus", "🇧🇾"),
    "belgium": ("Belgium", "🇧🇪"), "32": ("Belgium", "🇧🇪"),
    "bosnia": ("Bosnia and Herzegovina", "🇧🇦"), "387": ("Bosnia and Herzegovina", "🇧🇦"),
    "bulgaria": ("Bulgaria", "🇧🇬"), "359": ("Bulgaria", "🇧🇬"),
    "croatia": ("Croatia", "🇭🇷"), "385": ("Croatia", "🇭🇷"),
    "czech republic": ("Czech Republic", "🇨🇿"), "czechia": ("Czech Republic", "🇨🇿"), "420": ("Czech Republic", "🇨🇿"),
    "denmark": ("Denmark", "🇩🇰"), "45": ("Denmark", "🇩🇰"),
    "estonia": ("Estonia", "🇪🇪"), "372": ("Estonia", "🇪🇪"),
    "finland": ("Finland", "🇫🇮"), "358": ("Finland", "🇫🇮"),
    "france": ("France", "🇫🇷"), "33": ("France", "🇫🇷"),
    "germany": ("Germany", "🇩🇪"), "49": ("Germany", "🇩🇪"),
    "greece": ("Greece", "🇬🇷"), "30": ("Greece", "🇬🇷"),
    "hungary": ("Hungary", "🇭🇺"), "36": ("Hungary", "🇭🇺"),
    "iceland": ("Iceland", "🇮🇸"), "354": ("Iceland", "🇮🇸"),
    "ireland": ("Ireland", "🇮🇪"), "353": ("Ireland", "🇮🇪"),
    "italy": ("Italy", "🇮🇹"), "39": ("Italy", "🇮🇹"),
    "kosovo": ("Kosovo", "🇽🇰"), "383": ("Kosovo", "🇽🇰"),
    "latvia": ("Latvia", "🇱🇻"), "371": ("Latvia", "🇱🇻"),
    "liechtenstein": ("Liechtenstein", "🇱🇮"), "423": ("Liechtenstein", "🇱🇮"),
    "lithuania": ("Lithuania", "🇱🇹"), "370": ("Lithuania", "🇱🇹"),
    "luxembourg": ("Luxembourg", "🇱🇺"), "352": ("Luxembourg", "🇱🇺"),
    "malta": ("Malta", "🇲🇹"), "356": ("Malta", "🇲🇹"),
    "moldova": ("Moldova", "🇲🇩"), "373": ("Moldova", "🇲🇩"),
    "monaco": ("Monaco", "🇲🇨"), "377": ("Monaco", "🇲🇨"),
    "montenegro": ("Montenegro", "🇲🇪"), "382": ("Montenegro", "🇲🇪"),
    "netherlands": ("Netherlands", "🇳🇱"), "31": ("Netherlands", "🇳🇱"),
    "north macedonia": ("North Macedonia", "🇲🇰"), "389": ("North Macedonia", "🇲🇰"),
    "norway": ("Norway", "🇳🇴"), "47": ("Norway", "🇳🇴"),
    "poland": ("Poland", "🇵🇱"), "48": ("Poland", "🇵🇱"),
    "portugal": ("Portugal", "🇵🇹"), "351": ("Portugal", "🇵🇹"),
    "romania": ("Romania", "🇷🇴"), "40": ("Romania", "🇷🇴"),
    "russia": ("Russia", "🇷🇺"), "7": ("Russia", "🇷🇺"),
    "san marino": ("San Marino", "🇸🇲"), "378": ("San Marino", "🇸🇲"),
    "serbia": ("Serbia", "🇷🇸"), "381": ("Serbia", "🇷🇸"),
    "slovakia": ("Slovakia", "🇸🇰"), "421": ("Slovakia", "🇸🇰"),
    "slovenia": ("Slovenia", "🇸🇮"), "386": ("Slovenia", "🇸🇮"),
    "spain": ("Spain", "🇪🇸"), "34": ("Spain", "🇪🇸"),
    "sweden": ("Sweden", "🇸🇪"), "46": ("Sweden", "🇸🇪"),
    "switzerland": ("Switzerland", "🇨🇭"), "41": ("Switzerland", "🇨🇭"),
    "ukraine": ("Ukraine", "🇺🇦"), "380": ("Ukraine", "🇺🇦"),
    "uk": ("United Kingdom", "🇬🇧"), "united kingdom": ("United Kingdom", "🇬🇧"), "44": ("United Kingdom", "🇬🇧"),
    "vatican": ("Vatican City", "🇻🇦"), "379": ("Vatican City", "🇻🇦"),

    # Americas
    "argentina": ("Argentina", "🇦🇷"), "54": ("Argentina", "🇦🇷"),
    "bahamas": ("Bahamas", "🇧🇸"), "1242": ("Bahamas", "🇧🇸"),
    "barbados": ("Barbados", "🇧🇧"), "1246": ("Barbados", "🇧🇧"),
    "belize": ("Belize", "🇧🇿"), "501": ("Belize", "🇧🇿"),
    "bolivia": ("Bolivia", "🇧🇴"), "591": ("Bolivia", "🇧🇴"),
    "brazil": ("Brazil", "🇧🇷"), "55": ("Brazil", "🇧🇷"),
    "canada": ("Canada", "🇨🇦"), "1": ("Canada", "🇨🇦"),
    "chile": ("Chile", "🇨🇱"), "56": ("Chile", "🇨🇱"),
    "colombia": ("Colombia", "🇨🇴"), "57": ("Colombia", "🇨🇴"),
    "costa rica": ("Costa Rica", "🇨🇷"), "506": ("Costa Rica", "🇨🇷"),
    "cuba": ("Cuba", "🇨🇺"), "53": ("Cuba", "🇨🇺"),
    "dominica": ("Dominica", "🇩🇲"), "1767": ("Dominica", "🇩🇲"),
    "dominican republic": ("Dominican Republic", "🇩🇴"), "1809": ("Dominican Republic", "🇩🇴"),
    "ecuador": ("Ecuador", "🇪🇨"), "593": ("Ecuador", "🇪🇨"),
    "el salvador": ("El Salvador", "🇸🇻"), "503": ("El Salvador", "🇸🇻"),
    "grenada": ("Grenada", "🇬🇩"), "1473": ("Grenada", "🇬🇩"),
    "guatemala": ("Guatemala", "🇬🇹"), "502": ("Guatemala", "🇬🇹"),
    "guyana": ("Guyana", "🇬🇾"), "592": ("Guyana", "🇬🇾"),
    "haiti": ("Haiti", "🇭🇹"), "509": ("Haiti", "🇭🇹"),
    "honduras": ("Honduras", "🇭🇳"), "504": ("Honduras", "🇭🇳"),
    "jamaica": ("Jamaica", "🇯🇲"), "1876": ("Jamaica", "🇯🇲"),
    "mexico": ("Mexico", "🇲🇽"), "52": ("Mexico", "🇲🇽"),
    "nicaragua": ("Nicaragua", "🇳🇮"), "505": ("Nicaragua", "🇳🇮"),
    "panama": ("Panama", "🇵🇦"), "507": ("Panama", "🇵🇦"),
    "paraguay": ("Paraguay", "🇵🇾"), "595": ("Paraguay", "🇵🇾"),
    "peru": ("Peru", "🇵🇪"), "51": ("Peru", "🇵🇪"),
    "suriname": ("Suriname", "🇸🇷"), "597": ("Suriname", "🇸🇷"),
    "trinidad": ("Trinidad and Tobago", "🇹🇹"), "1868": ("Trinidad and Tobago", "🇹🇹"),
    "usa": ("United States", "🇺🇸"), "united states": ("United States", "🇺🇸"), "us": ("United States", "🇺🇸"),
    "uruguay": ("Uruguay", "🇺🇾"), "598": ("Uruguay", "🇺🇾"),
    "venezuela": ("Venezuela", "🇻🇪"), "58": ("Venezuela", "🇻🇪"),

    # Oceania
    "australia": ("Australia", "🇦🇺"), "61": ("Australia", "🇦🇺"),
    "fiji": ("Fiji", "🇫🇯"), "679": ("Fiji", "🇫🇯"),
    "kiribati": ("Kiribati", "🇰🇮"), "686": ("Kiribati", "🇰🇮"),
    "marshall islands": ("Marshall Islands", "🇲🇭"), "692": ("Marshall Islands", "🇲🇭"),
    "micronesia": ("Micronesia", "🇫🇲"), "691": ("Micronesia", "🇫🇲"),
    "nauru": ("Nauru", "🇳🇷"), "674": ("Nauru", "🇳🇷"),
    "new zealand": ("New Zealand", "🇳🇿"), "64": ("New Zealand", "🇳🇿"),
    "palau": ("Palau", "🇵🇼"), "680": ("Palau", "🇵🇼"),
    "papua new guinea": ("Papua New Guinea", "🇵🇬"), "675": ("Papua New Guinea", "🇵🇬"),
    "samoa": ("Samoa", "🇼🇸"), "685": ("Samoa", "🇼🇸"),
    "solomon islands": ("Solomon Islands", "🇸🇧"), "677": ("Solomon Islands", "🇸🇧"),
    "tonga": ("Tonga", "🇹🇴"), "676": ("Tonga", "🇹🇴"),
    "tuvalu": ("Tuvalu", "🇹🇻"), "688": ("Tuvalu", "🇹🇻"),
    "vanuatu": ("Vanuatu", "🇻🇺"), "678": ("Vanuatu", "🇻🇺"),
}


def auto_detect_country_and_flag(country_text: str, phone_or_range: str) -> tuple[str, str]:
    text_clean = (country_text or "").strip().lower()
    digits_only = re.sub(r"\D", "", phone_or_range or "")

    for key, (c_name, flag) in COUNTRY_FLAG_MAP.items():
        if not key.isdigit() and key == text_clean:
            return c_name, flag

    numeric_keys = sorted(
        [k for k in COUNTRY_FLAG_MAP.keys() if k.isdigit()],
        key=len,
        reverse=True
    )

    for prefix in numeric_keys:
        if digits_only.startswith(prefix):
            return COUNTRY_FLAG_MAP[prefix]

    return country_text if country_text else "Unknown", "🌐"


def mask_phone_number(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    if len(digits) >= 9:
        return f"{digits[:3]}{digits[3:6]}ⒶⓃⓊ{digits[-2:]}"
    elif len(digits) >= 6:
        return f"{digits[:3]}ANU{digits[-2:]}"
    return phone


def format_dm_otp_message(phone_number: str, country_name: str = "", flag_icon: str = "") -> str:
    _, resolved_flag = auto_detect_country_and_flag(country_name, phone_number)
    flag_to_use = flag_icon if (flag_icon and flag_icon != "🌐") else resolved_flag
    flag_prefix = f"{flag_to_use} " if (flag_to_use and flag_to_use != "🌐") else ""
    return f"📱 {flag_prefix}`{phone_number}`"


def format_otp_detail_line(sender: str, msg_text: str) -> str:
    """
    Classifies incoming OTP source/app and formats a clean status/detail line:
    - Official FB APK ('Laz+nxCarLW') -> '📱 Facebook official = 💬 is your Facebook code Laz+nxCarLW'
    - Messenger ('jMNXnpjFPrL') -> '📱 Massanger = 💬 is your Facebook code jMNXnpjFPrL'
    - FB Lite APK ('H29Q+Fsn4Sr') -> '🔹 Fb lite = 💬 is your Facebook code H29Q+Fsn4Sr'
    - Browser / HBX / Fast Account / Browser Type App ->
      '🌐 Via browser/HBX/Fast Account/Browser Type App = 💬 is your Facebook confirmation code m.facebook.com / START WITH FB-<Code> is your facebook code'
    """
    raw = (msg_text or "").strip()
    lower_msg = raw.lower()
    lower_sender = (sender or "").strip().lower()

    is_facebook = (
        ("facebook" in lower_msg)
        or ("messenger" in lower_msg)
        or ("m.facebook.com" in lower_msg)
        or ("fb-" in lower_msg)
        or ("fb" in lower_sender)
        or ("facebook" in lower_sender)
        or ("messenger" in lower_sender)
    )

    if is_facebook:
        if "laz+nxcarlw" in lower_msg:
            return "📱 Facebook official"
        if "jmnxnpjfprl" in lower_msg:
            return "📱 Massanger"
        if "h29q+fsn4sr" in lower_msg:
            return "🔹 Fb lite"
        if (
            "m.facebook.com" in lower_msg
            or "fb-" in lower_msg
            or "browser" in lower_msg
            or "hbx" in lower_msg
            or "fast account" in lower_msg
            or "confirmation code" in lower_msg
            or "code" in lower_msg
            or "<#>" in lower_msg
        ):
            return "🌐 Web app"

    cleaned = " ".join(raw.split())
    return cleaned if cleaned else "OTP Received"



def detect_message_language(text: str) -> str:
    """
    Detects message language across world scripts (including Amharic/Ethiopic)
    and Latin-script languages/OTP phrases.
    """
    s = (text or "").strip()
    if not s:
        return "Unknown"

    script_counts = {
        "Amharic": len(re.findall(r"[\u1200-\u137F]", s)),
        "Arabic": len(re.findall(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]", s)),
        "Cyrillic": len(re.findall(r"[\u0400-\u04FF]", s)),
        "Devanagari": len(re.findall(r"[\u0900-\u097F]", s)),
        "Bengali": len(re.findall(r"[\u0980-\u09FF]", s)),
        "Tamil": len(re.findall(r"[\u0B80-\u0BFF]", s)),
        "Telugu": len(re.findall(r"[\u0C00-\u0C7F]", s)),
        "Kannada": len(re.findall(r"[\u0C80-\u0CFF]", s)),
        "Malayalam": len(re.findall(r"[\u0D00-\u0D7F]", s)),
        "Gujarati": len(re.findall(r"[\u0A80-\u0AFF]", s)),
        "Punjabi": len(re.findall(r"[\u0A00-\u0A7F]", s)),
        "Odia": len(re.findall(r"[\u0B00-\u0B7F]", s)),
        "Sinhala": len(re.findall(r"[\u0D80-\u0DFF]", s)),
        "Thai": len(re.findall(r"[\u0E00-\u0E7F]", s)),
        "Lao": len(re.findall(r"[\u0E80-\u0EFF]", s)),
        "Khmer": len(re.findall(r"[\u1780-\u17FF\u19E0-\u19FF]", s)),
        "Myanmar": len(re.findall(r"[\u1000-\u109F]", s)),
        "Tibetan": len(re.findall(r"[\u0F00-\u0FFF]", s)),
        "Georgian": len(re.findall(r"[\u10A0-\u10FF\u2D00-\u2D2F]", s)),
        "Armenian": len(re.findall(r"[\u0530-\u058F]", s)),
        "Hebrew": len(re.findall(r"[\u0590-\u05FF]", s)),
        "Greek": len(re.findall(r"[\u0370-\u03FF]", s)),
        "Hangul": len(re.findall(r"[\uAC00-\uD7AF\u1100-\u11FF]", s)),
        "Hiragana/Katakana": len(re.findall(r"[\u3040-\u30FF]", s)),
        "CJK": len(re.findall(r"[\u4E00-\u9FFF]", s)),
        "Cherokee": len(re.findall(r"[\u13A0-\u13FF\uAB70-\uABBF]", s)),
        "Canadian Aboriginal": len(re.findall(r"[\u1400-\u167F]", s)),
        "Mongolian": len(re.findall(r"[\u1800-\u18AF]", s)),
        "N'Ko": len(re.findall(r"[\u07C0-\u07FF]", s)),
        "Tifinagh": len(re.findall(r"[\u2D30-\u2D7F]", s)),
        "Vai": len(re.findall(r"[\uA500-\uA63F]", s)),
    }

    top_script, top_cnt = max(script_counts.items(), key=lambda kv: kv[1])
    if top_cnt >= 1:
        # Distinguish specific languages inside shared scripts when clear markers exist
        if top_script == "Amharic":
            if re.search(r"[\u1270-\u1277\u12E8-\u12EF\u1360-\u1368]", s) and re.search(r"\b(ትግርኛ|ኮድ|መልእክት)\b", s):
                return "Tigrinya"
            return "Amharic"

        if top_script == "Arabic":
            if re.search(r"[\u0679\u0688\u0691\u0698\u06A9\u06AF\u06BA\u06BE\u06C1\u06CC\u06D2]", s):
                return "Urdu"
            if re.search(r"[\u067E\u0686\u0698\u06AF\u06A9\u06CC]", s) and not re.search(r"[\u0643\u064A\u0629]", s):
                return "Persian"
            return "Arabic"

        if top_script == "Cyrillic":
            if re.search(r"[іїєґІЇЄҐ]", s):
                return "Ukrainian"
            if re.search(r"[ўЎ]", s):
                return "Belarusian"
            if re.search(r"[ђћЂЋ]", s):
                return "Serbian"
            if re.search(r"[ќѓЌЃ]", s):
                return "Macedonian"
            if re.search(r"[ъЪ]", s) and re.search(r"\b(код|акаунт|потвърждение|вашият|е)\b", s.lower()):
                return "Bulgarian"
            return "Russian"

        script_map = {
            "Devanagari": "Hindi",
            "Bengali": "Bengali",
            "Tamil": "Tamil",
            "Telugu": "Telugu",
            "Kannada": "Kannada",
            "Malayalam": "Malayalam",
            "Gujarati": "Gujarati",
            "Punjabi": "Punjabi",
            "Odia": "Odia",
            "Sinhala": "Sinhala",
            "Thai": "Thai",
            "Lao": "Lao",
            "Khmer": "Khmer",
            "Myanmar": "Burmese",
            "Tibetan": "Tibetan",
            "Georgian": "Georgian",
            "Armenian": "Armenian",
            "Hebrew": "Hebrew",
            "Greek": "Greek",
            "Hangul": "Korean",
            "Hiragana/Katakana": "Japanese",
            "CJK": "Chinese",
            "Cherokee": "Cherokee",
            "Mongolian": "Mongolian",
            "N'Ko": "N'Ko",
            "Tifinagh": "Tamazight",
            "Vai": "Vai",
        }
        return script_map.get(top_script, top_script)

    cleaned = re.sub(r"<#>", " ", s)
    cleaned = re.sub(r"https?://\S+|www\.\S+|\b[a-z0-9.-]+\.[a-z]{2,}\b", " ", cleaned.lower())
    cleaned = re.sub(r"\b\d{3,8}\b", " ", cleaned)
    tokens = set(re.findall(r"[a-zà-öø-ÿ]+", cleaned))

    lang_keywords = {
        "French": {"votre", "code", "confirmation", "facebook", "whatsapp", "verification", "compte", "est", "de", "connexion", "securite", "mot", "passe", "utilisez"},
        "Spanish": {"tu", "codigo", "de", "confirmacion", "verificacion", "facebook", "whatsapp", "cuenta", "seguridad", "acceso", "es", "para"},
        "Portuguese": {"seu", "codigo", "de", "confirmacao", "verificacao", "facebook", "whatsapp", "conta", "seguranca", "acesso", "e", "para"},
        "Indonesian": {"kode", "verifikasi", "konfirmasi", "akun", "anda", "keamanan", "masuk", "adalah"},
        "Malay": {"kod", "pengesahan", "verifikasi", "akaun", "anda", "keselamatan", "log"},
        "Vietnamese": {"ma", "xac", "minh", "xac", "thuc", "tai", "khoan", "cua", "ban", "la"},
        "Turkish": {"dogrulama", "kodu", "hesap", "guvenlik", "icin", "onay", "sifreniz"},
        "Swahili": {"msimbo", "uthibitisho", "akaunti", "yako", "ni", "wa"},
        "German": {"dein", "bestatigungscode", "code", "konto", "sicherheit", "fur", "ist"},
        "Italian": {"il", "tuo", "codice", "di", "conferma", "verifica", "account", "sicurezza"},
        "Dutch": {"jouw", "je", "code", "bevestigingscode", "verificatiecode", "account", "voor", "is", "veiligheid"},
        "Polish": {"twoj", "kod", "potwierdzenia", "weryfikacyjny", "konto", "bezpieczenstwo", "logowania"},
        "Romanian": {"codul", "tau", "de", "confirmare", "verificare", "cont", "securitate", "este"},
        "Tagalog": {"ang", "iyong", "code", "beripikasyon", "kumpirmasyon", "account", "para", "sa"},
        "Hausa": {"lambar", "tabbatarwa", "asusun", "ka", "na", "tsaro"},
        "Yoruba": {"koodu", "ifidii", "akanti", "re", "fun", "aabo"},
        "Igbo": {"koodu", "nkwenye", "akaunti", "gi", "maka", "nchedo"},
        "Zulu": {"ikhodi", "yokuqinisekisa", "i-akhawunti", "yakho", "eyokuvikela"},
        "English": {"your", "is", "code", "confirmation", "verification", "login", "account", "security", "otp", "pin"},
    }

    best_lang = "English"
    best_score = 0
    for lang, kw_set in lang_keywords.items():
        score = len(tokens & kw_set)
        if score > best_score:
            best_score = score
            best_lang = lang

    return best_lang
def extract_code(message_text: str) -> str:
    match = re.search(r"\b\d{4,8}\b", message_text or "")
    return match.group(0) if match else "No code found"


# --- ZebraSMS API Client ---

class ZebraSMSClient:
    def __init__(self, api_key: str):
        self.base_url = ZEBRASMS_BASE_URL.rstrip("/")
        self.headers = {
            "MAuth": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        }
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(12.0, connect=8.0),
            limits=httpx.Limits(max_keepalive_connections=50, max_connections=200)
        )

    async def get_live_access(self, sender: str = None) -> dict:
        params = {"sender": sender} if sender else {}
        last_err = ""
        for attempt in range(2):
            try:
                response = await self.client.get(
                    f"{self.base_url}/publicapi/liveaccess",
                    headers=self.headers,
                    params=params,
                )
                if response.status_code != 200:
                    logging.warning(f"[zebrasms liveaccess] HTTP {response.status_code}: {response.text[:200]}")
                    return {"meta": {"code": -500, "error": f"HTTP {response.status_code}"}}
                data = response.json()
                if not isinstance(data, dict) or data.get("meta", {}).get("code") != 0:
                    logging.warning(f"[zebrasms liveaccess] Non-zero meta: {data}")
                return data
            except Exception as e:
                last_err = f"{type(e).__name__}: {e!r}"
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
        logging.error(f"[zebrasms liveaccess] Request error: {last_err}")
        return {"meta": {"code": -500, "error": last_err}}

    async def get_number(self, range_val: str) -> dict:
        try:
            payload = {"range": range_val}
            response = await self.client.post(
                f"{self.base_url}/publicapi/getnum",
                headers=self.headers,
                json=payload,
            )
            print(f"ZebraSMS getnum Response [{response.status_code}]: {response.text}")
            if response.status_code != 200:
                return {"meta": {"code": -500, "error": f"HTTP {response.status_code}"}}
            return response.json()
        except Exception as e:
            print(f"ZebraSMS getnum Exception: {e}")
            return {"meta": {"code": -500, "error": str(e)}}

    async def get_updates(self) -> dict:
        try:
            response = await self.client.get(
                f"{self.base_url}/publicapi/getupdate",
                headers=self.headers,
            )
            if response.status_code != 200:
                return {"meta": {"code": -500, "error": f"HTTP {response.status_code}"}}
            return response.json()
        except Exception as e:
            return {"meta": {"code": -500, "error": str(e)}}


# --- MK Network API v3 Client ---

class MKNetworkClient:
    def __init__(self, api_key: str):
        self.base_url = MKNETWORK_BASE_URL.rstrip("/")
        self.headers = {
            "mknetwork-key": api_key,
            "Content-Type": "application/json",
        }
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=6.0,
            limits=httpx.Limits(max_keepalive_connections=50, max_connections=200),
        )

    async def get_access_list(self, limit: int = 200, offset: int = 0) -> dict:
        for endpoint in ("/access_list", "/radar"):
            try:
                response = await self.client.get(
                    f"{self.base_url}{endpoint}",
                    headers=self.headers,
                    params={"limit": limit, "offset": offset},
                )
                if response.status_code == 404 and endpoint == "/access_list":
                    logging.info(f"[mknetwork {endpoint}] HTTP 404, trying fallback endpoint...")
                    continue
                if response.status_code != 200:
                    logging.warning(f"[mknetwork {endpoint}] HTTP {response.status_code}: {response.text[:200]}")
                    if endpoint == "/access_list":
                        continue
                    return {"meta": {"code": response.status_code, "status": "error"}}
                data = response.json()
                if isinstance(data, dict):
                    meta = data.get("meta")
                    if not isinstance(meta, dict):
                        meta = {}
                    raw_code = meta.get("code", data.get("code"))
                    status_str = str(meta.get("status") or data.get("status") or "").lower()
                    if raw_code is None:
                        if status_str in ("success", "ok", "") and ("data" in data or "rows" in data or "items" in data or "ranges" in data):
                            meta["code"] = 200
                    data["meta"] = meta
                    return data
                if isinstance(data, list):
                    return {"meta": {"code": 200, "status": "success"}, "data": data}
                return {"meta": {"code": -500, "status": "error"}}
            except Exception as e:
                logging.error(f"[mknetwork {endpoint}] Request error: {e}")
                if endpoint == "/access_list":
                    continue
                return {"meta": {"code": -500, "status": "error", "error": str(e)}}
        return {"meta": {"code": -500, "status": "error"}}

    async def get_number(self, range_val: str) -> dict:
        try:
            payload = {"range": range_val}
            response = await self.client.post(
                f"{self.base_url}/getnum/number",
                headers=self.headers,
                json=payload,
            )
            print(f"MKNetwork getnum Response [{response.status_code}]: {response.text}")
            if response.status_code != 200:
                return {"meta": {"code": response.status_code, "status": "error"}}
            return response.json()
        except Exception as e:
            print(f"MKNetwork getnum Exception: {e}")
            return {"meta": {"code": -500, "status": "error", "error": str(e)}}

    async def check_status(self, request_ids: list[int]) -> dict:
        if not request_ids:
            return {"meta": {"code": 200, "status": "success"}, "data": {"results": []}}
        try:
            payload = {"request_ids": request_ids[:100]}
            response = await self.client.post(
                f"{self.base_url}/check/status",
                headers=self.headers,
                json=payload,
            )
            if response.status_code != 200:
                logging.warning(f"[mknetwork check/status] HTTP {response.status_code}: {response.text[:200]}")
                return {"meta": {"code": response.status_code, "status": "error"}}
            return response.json()
        except Exception as e:
            logging.error(f"[mknetwork check/status] Request error: {e}")
            return {"meta": {"code": -500, "status": "error", "error": str(e)}}


class ZenexClient:
    def __init__(self, api_key: str):
        self.core_base_url = ZENEX_CORE_BASE_URL.rstrip("/")
        self.web_base_url = ZENEX_WEB_BASE_URL.rstrip("/")
        self.headers = {
            "mapikey": api_key,
            "Content-Type": "application/json",
        }
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=6.0,
            limits=httpx.Limits(max_keepalive_connections=50, max_connections=200),
        )

    async def get_active_ranges(self) -> dict:
        try:
            response = await self.client.get(
                f"{self.core_base_url}/v1/active-ranges",
                headers=self.headers,
            )
            if response.status_code != 200:
                logging.warning(f"[zenex active-ranges] HTTP {response.status_code}: {response.text[:200]}")
                return {"success": False, "meta": {"code": response.status_code}}
            return response.json()
        except Exception as e:
            logging.error(f"[zenex active-ranges] Request error: {e}")
            return {"success": False, "meta": {"code": -500, "error": str(e)}}

    async def get_number(self, range_val: str, is_national: bool = False, remove_plus: bool = False) -> dict:
        try:
            payload = {
                "range": range_val,
                "is_national": is_national,
                "remove_plus": remove_plus,
            }
            response = await self.client.post(
                f"{self.core_base_url}/v1/getnum",
                headers=self.headers,
                json=payload,
            )
            print(f"Zenex getnum Response [{response.status_code}]: {response.text}")
            if response.status_code != 200:
                return {"meta": {"code": response.status_code, "status": "error"}}
            return response.json()
        except Exception as e:
            print(f"Zenex getnum Exception: {e}")
            return {"meta": {"code": -500, "status": "error", "error": str(e)}}

    async def get_numsuccess_info(self) -> dict:
        try:
            response = await self.client.get(
                f"{self.core_base_url}/v1/numsuccess/info",
                headers=self.headers,
            )
            if response.status_code != 200:
                logging.warning(f"[zenex numsuccess/info] HTTP {response.status_code}: {response.text[:200]}")
                return {"meta": {"code": response.status_code, "status": "error"}}
            return response.json()
        except Exception as e:
            logging.error(f"[zenex numsuccess/info] Request error: {e}")
            return {"meta": {"code": -500, "status": "error", "error": str(e)}}

    async def get_global_broadcast(self) -> dict:
        try:
            response = await self.client.get(
                f"{self.web_base_url}/api/v1/global-broadcast",
                headers=self.headers,
            )
            if response.status_code != 200:
                return {"success": False}
            return response.json()
        except Exception as e:
            logging.debug(f"[zenex global-broadcast] Request error: {e}")
            return {"success": False}


zebrasms_client = ZebraSMSClient(ZEBRASMS_API_KEY) if ZEBRASMS_API_KEY else None
mknetwork_client = MKNetworkClient(MKNETWORK_API_KEY) if MKNETWORK_API_KEY else None
zenex_client = ZenexClient(ZENEX_API_KEY) if ZENEX_API_KEY else None


def _disambiguate_service_labels(raw_items: list[dict]) -> list[dict]:
    """
    When multiple providers offer the exact same sender ID [Service] (for example,
    ZebraSMS and MK Network both have 'Facebook'), keeps the first occurrence as
    'Facebook', the second distinct provider as 'Facebook [1]', the third as
    'Facebook [2]', and so on, while keeping the same provider's ranges under the
    same label.
    """
    provider_label_map: dict[tuple[str, str], str] = {}
    base_provider_counts: dict[str, int] = {}

    out = []
    for item in raw_items:
        row = dict(item)
        base_srv = (row.get("service") or "").strip()
        prov = (row.get("provider") or "zebrasms").strip().lower()
        key = (base_srv, prov)

        if key not in provider_label_map:
            seen_count = base_provider_counts.get(base_srv, 0)
            if seen_count == 0:
                assigned_label = base_srv
            else:
                assigned_label = f"{base_srv} [{seen_count}]"
            provider_label_map[key] = assigned_label
            base_provider_counts[base_srv] = seen_count + 1

        row["display_service"] = provider_label_map[key]
        out.append(row)
    return out


async def _build_live_and_managed_ranges() -> list:
    """
    Combines saved DB/fallback ranges with live ranges from ZebraSMS and MK Network v3:
    - Keeps both DB managed ranges and live auto-ranges without DB ranges starving live slots.
    - Retains last known live rows if a single API poll fails or returns empty.
    - Keeps exact sender casing (does not combine 'FACEBOOK' and 'Facebook').
    - Ignores duplicate ranges for the same sender ID.
    - Caps live auto-ranges at 10 per sender ID while keeping saved DB ranges visible.
    """
    per_sender_ranges = {}
    per_sender_seen = {}

    def add_range_entry(
        srv: str,
        rng: str,
        country: str,
        flag: str,
        provider: str,
        from_db: bool,
        enforce_cap: bool = True,
    ) -> bool:
        srv_clean = (srv or "").strip()
        rng_clean = (rng or "").strip()
        if not srv_clean or not rng_clean:
            return False
        if not from_db and not is_allowed_social_sender(srv_clean):
            return False

        per_sender_ranges.setdefault(srv_clean, [])
        per_sender_seen.setdefault(srv_clean, set())

        if rng_clean in per_sender_seen[srv_clean]:
            return False

        if enforce_cap:
            live_count = sum(1 for item in per_sender_ranges[srv_clean] if not item.get("from_db"))
            if live_count >= 10:
                return False

        c_name, detected_flag = auto_detect_country_and_flag(country, rng_clean)
        per_sender_seen[srv_clean].add(rng_clean)
        per_sender_ranges[srv_clean].append({
            "service": srv_clean,
            "country": c_name,
            "flag": flag if flag and flag != "🌐" else detected_flag,
            "range": rng_clean,
            "provider": provider or "zebrasms",
            "from_db": from_db,
        })
        return True

    # 1. Saved DB / fallback ranges
    managed_rows = await asyncio.to_thread(db_get_all_managed_ranges)
    for r in managed_rows:
        add_range_entry(
            srv=r.get("service", ""),
            rng=r.get("range", ""),
            country=r.get("country", ""),
            flag=r.get("flag", ""),
            provider=r.get("provider", "zebrasms"),
            from_db=True,
            enforce_cap=False,
        )

    # 2. Fetch live ranges from ZebraSMS (/publicapi/liveaccess)
    zebra_live_rows = list(_liveaccess_cache.get("zebra_live_rows") or [])
    if zebrasms_client:
        res = await zebrasms_client.get_live_access()
        if isinstance(res, dict) and res.get("meta", {}).get("code") == 0:
            fetched_rows = res.get("data", {}).get("rows", []) or []
            if fetched_rows:
                zebra_live_rows = fetched_rows
                _liveaccess_cache["zebra_live_rows"] = fetched_rows
            elif zebra_live_rows:
                logging.warning("[zebrasms liveaccess] Empty rows returned; preserving previous live ranges.")
        elif zebra_live_rows:
            logging.warning("[zebrasms liveaccess] API error/rate-limit; preserving previous live ranges.")

    live_added = 0
    for row in zebra_live_rows:
        srv = (row.get("sender") or "").strip()
        if not srv or not is_allowed_social_sender(srv):
            continue
        for rng in (row.get("ranges") or []):
            if add_range_entry(
                srv=srv,
                rng=str(rng),
                country="",
                flag="",
                provider="zebrasms",
                from_db=False,
                enforce_cap=True,
            ):
                live_added += 1

    # 3. Fetch live ranges from MK Network (/access_list or /radar)
    mk_items = list(_liveaccess_cache.get("mk_access_items") or [])
    if mknetwork_client:
        mk_res = await mknetwork_client.get_access_list(limit=200, offset=0)
        mk_code = mk_res.get("meta", {}).get("code") if isinstance(mk_res, dict) else None
        if isinstance(mk_res, dict) and mk_code in (200, 0):
            raw_data = mk_res.get("data") if "data" in mk_res else mk_res
            if isinstance(raw_data, list):
                fetched_mk = raw_data
            elif isinstance(raw_data, dict):
                fetched_mk = (
                    raw_data.get("rows")
                    or raw_data.get("items")
                    or raw_data.get("ranges")
                    or raw_data.get("list")
                    or raw_data.get("data")
                    or []
                )
                if isinstance(fetched_mk, dict):
                    # Handle dict keyed by sender/service or range
                    expanded_from_dict = []
                    for k, v in fetched_mk.items():
                        if isinstance(v, list):
                            expanded_from_dict.append({"sender": k, "ranges": v})
                        elif isinstance(v, dict):
                            entry = dict(v)
                            entry.setdefault("sender", k)
                            expanded_from_dict.append(entry)
                        elif isinstance(v, str):
                            expanded_from_dict.append({"sender": k, "range": v})
                    fetched_mk = expanded_from_dict
            else:
                fetched_mk = []
            if fetched_mk:
                mk_items = fetched_mk
                _liveaccess_cache["mk_access_items"] = fetched_mk
                logging.info(f"[mknetwork access_list] Fetched {len(fetched_mk)} raw entries.")
            else:
                logging.warning(f"[mknetwork access_list] Empty items returned; meta={mk_res.get('meta')}, keys={list(raw_data.keys()) if isinstance(raw_data, dict) else type(raw_data).__name__}")
        else:
            logging.warning(f"[mknetwork access_list] API error/rate-limit (code={mk_code}); preserving previous MK live ranges.")

    def _extract_mk_range_and_country(rng_obj, fallback_country: str) -> tuple[str, str]:
        if isinstance(rng_obj, dict):
            r_val = str(
                rng_obj.get("range")
                or rng_obj.get("prefix")
                or rng_obj.get("code")
                or rng_obj.get("name")
                or ""
            ).strip()
            c_val = str(rng_obj.get("country") or rng_obj.get("country_name") or fallback_country or "").strip()
            return r_val, c_val
        return str(rng_obj or "").strip(), fallback_country

    for item in mk_items:
        if not isinstance(item, dict):
            continue
        srv = (
            item.get("sender")
            or item.get("service")
            or item.get("operator")
            or item.get("app")
            or ""
        ).strip()
        base_country = (item.get("country") or item.get("country_name") or "").strip()
        rng_list = item.get("ranges") or item.get("prefixes")
        if isinstance(rng_list, list) and rng_list:
            for rng in rng_list:
                r_str, c_str = _extract_mk_range_and_country(rng, base_country)
                if srv and r_str and is_allowed_social_sender(srv):
                    if add_range_entry(
                        srv=srv,
                        rng=r_str,
                        country=c_str,
                        flag="",
                        provider="mknetwork",
                        from_db=False,
                        enforce_cap=True,
                    ):
                        live_added += 1
        else:
            rng_single_raw = item.get("range") or item.get("prefix")
            r_str, c_str = _extract_mk_range_and_country(rng_single_raw, base_country)
            if srv and r_str and is_allowed_social_sender(srv):
                if add_range_entry(
                    srv=srv,
                    rng=r_str,
                    country=c_str,
                    flag="",
                    provider="mknetwork",
                    from_db=False,
                    enforce_cap=True,
                ):
                    live_added += 1

    # 4. Fetch live active ranges from Zenex Core API v4.0 (/v1/active-ranges)
    zenex_items = list(_liveaccess_cache.get("zenex_active_ranges") or [])
    if zenex_client:
        zx_res = await zenex_client.get_active_ranges()
        if isinstance(zx_res, dict) and (zx_res.get("success") is True or zx_res.get("meta", {}).get("code") == 200):
            zx_data = zx_res.get("data", {})
            if isinstance(zx_data, dict):
                fetched_zx = zx_data.get("active_ranges") or zx_data.get("ranges") or zx_data.get("rows") or []
            elif isinstance(zx_data, list):
                fetched_zx = zx_data
            else:
                fetched_zx = []
            if fetched_zx:
                zenex_items = fetched_zx
                _liveaccess_cache["zenex_active_ranges"] = fetched_zx
            elif zenex_items:
                logging.warning("[zenex active-ranges] Empty ranges returned; preserving previous Zenex live ranges.")
        elif zenex_items:
            logging.warning("[zenex active-ranges] API error/rate-limit; preserving previous Zenex live ranges.")

    for item in zenex_items:
        if not isinstance(item, dict):
            continue
        srv = (item.get("service") or item.get("sender") or "").strip()
        rng = str(item.get("range") or item.get("prefix") or "").strip()
        country = (item.get("country") or "").strip()
        if srv and rng and is_allowed_social_sender(srv):
            if add_range_entry(
                srv=srv,
                rng=rng,
                country=country,
                flag="",
                provider="zenex",
                from_db=False,
                enforce_cap=True,
            ):
                live_added += 1

    logging.info(
        f"[ranges] zebra_rows={len(zebra_live_rows)}, mk_items={len(mk_items)}, "
        f"zenex_items={len(zenex_items)}, db_rows={len(managed_rows)}, live_added={live_added}"
    )

    combined = []
    for ranges_list in per_sender_ranges.values():
        combined.extend(ranges_list)

    combined = _disambiguate_service_labels(combined)

    if combined:
        _liveaccess_cache["ranges"] = combined
        _liveaccess_cache["updated_at"] = time.monotonic()

    return combined


async def get_live_and_managed_ranges(force_refresh: bool = False) -> list:
    """Returns cached live + managed ranges, refreshing when stale or using stale cache on transient errors."""
    now = time.monotonic()
    if (
        not force_refresh
        and _liveaccess_cache["ranges"]
        and (now - _liveaccess_cache["updated_at"]) < LIVEACCESS_CACHE_TTL_SECONDS
    ):
        return _liveaccess_cache["ranges"]

    async with _liveaccess_lock:
        now = time.monotonic()
        if (
            not force_refresh
            and _liveaccess_cache["ranges"]
            and (now - _liveaccess_cache["updated_at"]) < LIVEACCESS_CACHE_TTL_SECONDS
        ):
            return _liveaccess_cache["ranges"]

        fresh = await _build_live_and_managed_ranges()
        if fresh:
            return fresh
        if _liveaccess_cache["ranges"]:
            logging.warning("[liveaccess] Falling back to cached ranges after empty/error response.")
            return _liveaccess_cache["ranges"]
        return fresh


async def liveaccess_auto_refresh_loop():
    """Periodically refreshes auto-ranging cache in the background."""
    while True:
        try:
            await get_live_and_managed_ranges(force_refresh=True)
        except Exception as e:
            logging.error(f"Error in liveaccess auto-refresh loop: {e}")
        await asyncio.sleep(LIVEACCESS_REFRESH_INTERVAL_SECONDS)


def _sanitize_button_url(raw_url: str | None) -> str | None:
    u = (raw_url or "").strip()
    if not u:
        return None
    if u.startswith(("https://", "http://", "tg://")):
        return u
    if u.startswith("@") and len(u) > 1:
        return f"https://t.me/{u[1:]}"
    return None


async def build_channel_keyboard(bot, otp_code: str, include_bot_button: bool = True) -> InlineKeyboardMarkup:
    bot_info = await bot.get_me()
    bot_username = (bot_info.username or "").lstrip("@")

    first_row = [
        InlineKeyboardButton(f"📋 Copy {otp_code}", copy_text=CopyTextButton(text=str(otp_code)), style=random_btn_style())
    ]
    if include_bot_button and bot_username:
        first_row.append(InlineKeyboardButton("🤖 Bot", url=f"https://t.me/{bot_username}", style=random_btn_style()))

    return InlineKeyboardMarkup([
        first_row,
        [InlineKeyboardButton("👨💻 Developer", url="https://t.me/anstans", style=random_btn_style())],
    ])


async def auto_delete_allocation_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, alloc_key: str):
    """Waits 15 minutes (900 seconds) and deletes the message if no OTP arrived."""
    await asyncio.sleep(900)
    if alloc_key in active_allocations:
        active_allocations.pop(alloc_key, None)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception as e:
            logging.error(f"Error auto-deleting message after 15 min: {e}")


def _format_html_table_fallback(
    header_title: str,
    rows_spec: list[tuple[str, str, str]],
    detail_line: str,
    language_line: str = "",
) -> str:
    """
    Renders a clean, escape-safe HTML message with a monospace table block
    that never breaks on special characters or unclosed Markdown markers.
    """
    safe_header = html.escape(header_title or "")
    safe_detail = html.escape(detail_line or "")
    col1_w = max((len((label or "").strip()) for _, label, _ in rows_spec), default=7)
    col1_w = max(col1_w, 7)

    lines = []
    for icon, label, value in rows_spec:
        icon_s = html.escape((icon or "").strip())
        label_s = html.escape((label or "").strip())
        val_s = html.escape((value or "").strip())
        prefix = f"{icon_s} " if icon_s else ""
        lines.append(f"{prefix}{label_s:<{col1_w}} | {val_s}")

    table_html = "<pre>" + chr(10).join(lines) + "</pre>"
    parts = []
    if safe_header:
        parts.append(f"<b>{safe_header}</b>")
    parts.append(table_html)
    if safe_detail:
        parts.append(f"✅ <code>{safe_detail}</code>")
    if language_line:
        parts.append(f"🌐 <b>Language:</b> <code>{html.escape(language_line)}</code>")
    return chr(10).join(parts)


def _build_send_rich_message_payload(
    chat_id: int,
    header_title: str,
    rows_spec: list[tuple[str, str, str]],
    detail_line: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    language_line: str = "",
) -> dict:
    """
    Builds a Telegram Bot API 10.1+ sendRichMessage payload using Markdown table syntax
    with optional custom emoji IDs via CUSTOM_EMOJI_MAP.
    """
    custom_map_raw = os.getenv("CUSTOM_EMOJI_MAP", "").strip()
    custom_emoji_map: dict[str, str] = {}
    if custom_map_raw:
        try:
            parsed_map = json.loads(custom_map_raw)
            if isinstance(parsed_map, dict):
                custom_emoji_map = {str(k): str(v) for k, v in parsed_map.items() if k and v}
        except Exception:
            pass

    def md_cell(text_val: str) -> str:
        return (text_val or "").replace("|", chr(92) + "|").replace(chr(10), " ").strip()

    md_lines = []
    if header_title:
        md_lines.append(f"**{md_cell(header_title)}**")
        md_lines.append("")

    md_lines.append("| Field | Details |")
    md_lines.append("| --- | --- |")
    for icon, label, value in rows_spec:
        icon_s = (icon or "").strip()
        label_s = (label or "").strip()
        val_s = (value or "").strip()
        left_txt = f"{icon_s} **{md_cell(label_s)}**" if icon_s else f"**{md_cell(label_s)}**"
        right_txt = f"**{md_cell(val_s)}**" if label_s.upper() == "CODE" else md_cell(val_s)
        md_lines.append(f"| {left_txt} | {right_txt} |")

    if detail_line:
        md_lines.append("")
        md_lines.append(f"✅ `{md_cell(detail_line)}`")
    if language_line:
        md_lines.append(f"🌐 **Language:** `{md_cell(language_line)}`")

    markdown_body = chr(10).join(md_lines)
    entities = []
    if custom_emoji_map:
        search_start = 0
        for emoji_char, emoji_id in custom_emoji_map.items():
            if not emoji_char or not emoji_id:
                continue
            idx = markdown_body.find(emoji_char, search_start)
            if idx == -1:
                idx = markdown_body.find(emoji_char)
            if idx != -1:
                utf16_offset = len(markdown_body[:idx].encode("utf-16-le")) // 2
                utf16_length = len(emoji_char.encode("utf-16-le")) // 2
                entities.append({
                    "type": "custom_emoji",
                    "offset": utf16_offset,
                    "length": utf16_length,
                    "custom_emoji_id": str(emoji_id),
                })

    payload: dict = {
        "chat_id": chat_id,
        "content": {
            "type": "markdown",
            "text": markdown_body,
        },
    }
    if entities:
        payload["content"]["entities"] = entities
    if reply_markup:
        payload["reply_markup"] = reply_markup.to_dict()
    return payload


async def _send_native_table_or_fallback(
    bot,
    chat_id: int,
    header_title: str,
    rows_spec: list[tuple[str, str, str]],
    detail_line: str,
    fallback_text: str,
    reply_markup=None,
    language_line: str = "",
) -> bool:
    """
    Attempts Bot API 10.1+ sendRichMessage for native Telegram table rendering;
    automatically falls back to clean HTML formatting if sendRichMessage is unsupported.
    """
    html_fallback = _format_html_table_fallback(
        header_title=header_title,
        rows_spec=rows_spec,
        detail_line=detail_line,
        language_line=language_line,
    )
    use_native = os.getenv("ENABLE_NATIVE_TABLES", "false").strip().lower() in ("1", "true", "yes", "on")
    if use_native and getattr(bot, "token", None):
        raw_base = str(getattr(bot, "base_url", "https://api.telegram.org/bot") or "https://api.telegram.org/bot").strip()
        if f"/bot{bot.token}" in raw_base:
            api_url = raw_base.split(f"/bot{bot.token}", 1)[0].rstrip("/") + f"/bot{bot.token}/sendRichMessage"
        elif raw_base.rstrip("/").endswith("/bot"):
            api_url = raw_base.rstrip("/") + f"{bot.token}/sendRichMessage"
        else:
            api_url = f"https://api.telegram.org/bot{bot.token}/sendRichMessage"
        payload = _build_send_rich_message_payload(
            chat_id=chat_id,
            header_title=header_title,
            rows_spec=rows_spec,
            detail_line=detail_line,
            reply_markup=reply_markup,
            language_line=language_line,
        )
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.post(api_url, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("ok"):
                        return True
                else:
                    logging.warning(f"[rich_message] /sendRichMessage HTTP {resp.status_code} (falling back to HTML): {resp.text[:200]}")
        except Exception as e:
            logging.warning(f"[rich_message] /sendRichMessage error for {chat_id} (falling back to HTML): {e}")

    return await _safe_send_broadcast_message(
        bot=bot,
        chat_id=chat_id,
        text=html_fallback,
        reply_markup=reply_markup,
        parse_mode="HTML",
    )


async def _safe_send_broadcast_message(
    bot,
    chat_id: int,
    text: str,
    reply_markup=None,
    parse_mode: str = "Markdown",
) -> bool:
    """Sends a broadcast message safely while respecting Telegram rate limits and blocked users."""
    for attempt in range(2):
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
            return True
        except RetryAfter as err:
            await asyncio.sleep(float(err.retry_after) + 0.5)
        except Forbidden:
            return False
        except Exception as e:
            if attempt == 0:
                await asyncio.sleep(0.2)
            else:
                logging.debug(f"Broadcast send error to {chat_id}: {e}")
                return False
    return False


async def maybe_broadcast_db_range_country_alert(
    app,
    target_number: str,
    country_name: str,
    flag_icon: str,
    sender: str,
    otp_code: str,
    msg_text: str,
):
    """
    When an OTP matches a DB-saved range and no alert has been sent for that country
    in the last 30 minutes (or it is a new country), broadcasts to all subscribers,
    CHANNEL_CHAT_ID, and tracked groups.
    """
    db_ranges = await asyncio.to_thread(db_get_all_managed_ranges)
    matched_db_range = find_matching_db_range(target_number, db_ranges)
    if not matched_db_range:
        return

    resolved_country, resolved_flag = auto_detect_country_and_flag(
        matched_db_range.get("country") or country_name,
        target_number,
    )
    if matched_db_range.get("flag") and matched_db_range.get("flag") != "🌐":
        resolved_flag = matched_db_range["flag"]
    elif flag_icon and flag_icon != "🌐":
        resolved_flag = flag_icon

    country_key = resolved_country.strip().lower()
    if not country_key or country_key == "unknown":
        return

    now = time.monotonic()
    async with _country_broadcast_lock:
        last_sent = last_country_broadcast_at.get(country_key, 0.0)
        if last_sent and (now - last_sent) < COUNTRY_BROADCAST_COOLDOWN_SECONDS:
            return
        last_country_broadcast_at[country_key] = now

    masked_num = mask_phone_number(target_number)
    db_range_val = (matched_db_range.get("range") or "").strip()
    db_provider = (matched_db_range.get("provider") or "zebrasms").strip()
    sender_label = (sender or "OTP").strip()
    country_label = (resolved_country or "Unknown").strip()
    flag_label = (resolved_flag or "🌐").strip()
    code_label = str(otp_code or "").strip()

    col1_w = 8
    alert_table_block = "\n".join([
        f"🌐 {'COUNTRY':<{col1_w}} | {flag_label} {country_label}",
        f"🔢 {'RANGE':<{col1_w}} | {db_range_val}",
        f"» {'NUMBER':<{col1_w}} | {masked_num}",
        f"👤 {'SENDER':<{col1_w}} | {sender_label}",
        f"❤ {'CODE':<{col1_w}} | {code_label}",
    ])
    alert_detail_line = format_otp_detail_line(sender_label, msg_text)

    alert_text = (
        "🌍 *NEW COUNTRY 30 min* 🌍\n"
        f"```text\n{alert_table_block}\n```\n"
        f"✅ `{alert_detail_line}`"
    )
    alert_keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"📱 Get Number ({db_range_val})",
                callback_data=f"prov_{db_provider}_{db_range_val}", style=random_btn_style())
        ]
    ])

    target_chats: list[int] = []
    seen_targets: set[int] = set()

    if CHANNEL_CHAT_ID:
        target_chats.append(CHANNEL_CHAT_ID)
        seen_targets.add(CHANNEL_CHAT_ID)

    for gid in await asyncio.to_thread(db_get_all_groups):
        if gid not in seen_targets:
            target_chats.append(gid)
            seen_targets.add(gid)

    for uid in await asyncio.to_thread(db_get_all_users):
        if uid not in seen_targets:
            target_chats.append(uid)
            seen_targets.add(uid)

    alert_rows_spec = [
        ("🌐", "COUNTRY", f"{flag_label} {country_label}"),
        ("🔢", "RANGE", db_range_val),
        ("»", "NUMBER", masked_num),
        ("👤", "SENDER", sender_label),
        ("❤", "CODE", code_label),
    ]
    for chat_target in target_chats:
        await _send_native_table_or_fallback(
            bot=app.bot,
            chat_id=chat_target,
            header_title="🌍 NEW COUNTRY 30 min 🌍",
            rows_spec=alert_rows_spec,
            detail_line=alert_detail_line,
            fallback_text=alert_text,
            reply_markup=alert_keyboard,
        )
        await asyncio.sleep(0.04)


async def cmd_test_sms(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dummy_number = "+225011234567"
    dummy_sender = "FB NEW"
    dummy_message = "<#> 07520 is your Facebook code\nLaz+nxCarLW"
    country_name, flag_icon = auto_detect_country_and_flag("Ivory Coast", dummy_number)

    code = extract_code(dummy_message)
    masked_num = mask_phone_number(dummy_number)

    dm_text = format_dm_otp_message(dummy_number, country_name, flag_icon)
    copy_keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{code}", copy_text=CopyTextButton(text=str(code)), style=random_btn_style())]
    ])
    await update.message.reply_text(dm_text, parse_mode="Markdown", reply_markup=copy_keyboard)

    if CHANNEL_CHAT_ID:
        sender_label = (dummy_sender or "OTP").strip()
        country_label = (country_name or "Unknown").strip()
        flag_label = (flag_icon or "🌐").strip()
        code_label = str(code or "").strip()
        col1_w = 8
        channel_table_block = "\n".join([
            f"» {'NUMBER':<{col1_w}} | {masked_num}",
            f"🌐 {'COUNTRY':<{col1_w}} | {flag_label} {country_label}",
            f"❤ {'CODE':<{col1_w}} | {code_label}",
        ])
        channel_detail_line = format_otp_detail_line(sender_label, dummy_message)
        detected_lang = detect_message_language(dummy_message)
        channel_text = (
            f"📢 *{sender_label} • OTP • RCV*\n"
            f"```text\n{channel_table_block}\n```\n"
            f"✅ `{channel_detail_line}`\n"
            f"🌐 *Language:* `{detected_lang}`"
        )
        channel_keyboard = await build_channel_keyboard(context.bot, code, include_bot_button=True)
        try:
            test_rows_spec = [
                ("»", "NUMBER", masked_num),
                ("🌐", "COUNTRY", f"{flag_label} {country_label}"),
                ("❤", "CODE", code_label),
            ]
            sent_ok = await _send_native_table_or_fallback(
                bot=context.bot,
                chat_id=CHANNEL_CHAT_ID,
                header_title=f"📢 {sender_label} • OTP • RCV",
                rows_spec=test_rows_spec,
                detail_line=channel_detail_line,
                fallback_text=channel_text,
                reply_markup=channel_keyboard,
                language_line=detected_lang,
            )
            if not sent_ok:
                raise RuntimeError("Telegram rejected channel message")
            await update.message.reply_text("✅ Test message successfully sent to Channel!")
        except Exception as err:
            await update.message.reply_text(f"❌ Failed to send to Channel: `{err}`", parse_mode="Markdown")

    asyncio.create_task(
        forward_otp_to_groups(
            app=context.application,
            target_number=dummy_number,
            country_name=country_name,
            flag_icon=flag_icon,
            sender=dummy_sender,
            otp_code=code,
            msg_text=dummy_message,
        )
    )

async def forward_otp_to_groups(
    app,
    target_number: str,
    country_name: str,
    flag_icon: str,
    sender: str,
    otp_code: str,
    msg_text: str,
):
    """Forwards received OTPs to tracked/configured groups in a clean table-like monospace layout matching the screenshot."""
    group_chats: list[int] = []
    seen_groups: set[int] = set()

    for gid in await asyncio.to_thread(db_get_all_groups):
        if gid and gid not in seen_groups:
            group_chats.append(gid)
            seen_groups.add(gid)

    if not group_chats:
        return

    masked_num = mask_phone_number(target_number)
    sender_label = (sender or "OTP").strip()
    country_label = (country_name or "Unknown").strip()
    flag_label = (flag_icon or "🌐").strip()
    code_label = str(otp_code or "").strip()
    sms_body = (msg_text or "").strip()

    # Align labels & values in a monospace table block so it renders cleanly on mobile Telegram
    col1_w = 8
    table_lines = [
        f"» {'NUMBER':<{col1_w}} | {masked_num}",
        f"🌐 {'COUNTRY':<{col1_w}} | {flag_label} {country_label}",
        f"❤ {'CODE':<{col1_w}} | {code_label}",
    ]
    table_block = "\n".join(table_lines)

    detail_line = format_otp_detail_line(sender_label, sms_body)
    detected_lang = detect_message_language(sms_body)

    group_text = (
        f"⚡ *{sender_label} • OTP • RCV* ⚡\n"
        f"```text\n{table_block}\n```\n"
        f"✅ `{detail_line}`\n"
        f"🌐 *Language:* `{detected_lang}`"
    )

    bot_username = await get_cached_bot_username(app.bot)
    buttons_row_1 = []
    safe_fwd_ch_url = _sanitize_button_url(CHANNEL_URL)
    if safe_fwd_ch_url and safe_fwd_ch_url != "https://t.me/":
        buttons_row_1.append(InlineKeyboardButton("↗ CHANNEL", url=safe_fwd_ch_url, style=random_btn_style()))
    if bot_username:
        buttons_row_1.append(InlineKeyboardButton("↗ NUMBER", url=f"https://t.me/{bot_username}", style=random_btn_style()))

    keyboard_rows = []
    if buttons_row_1:
        keyboard_rows.append(buttons_row_1)
    keyboard_rows.append([
        InlineKeyboardButton(f"📋 Copy OTP: {code_label}", copy_text=CopyTextButton(text=code_label), style=random_btn_style())
    ])
    group_keyboard = InlineKeyboardMarkup(keyboard_rows)

    group_rows_spec = [
        ("»", "NUMBER", masked_num),
        ("🌐", "COUNTRY", f"{flag_label} {country_label}"),
        ("❤", "CODE", code_label),
    ]
    for gid in group_chats:
        await _send_native_table_or_fallback(
            bot=app.bot,
            chat_id=gid,
            header_title=f"⚡ {sender_label} • OTP • RCV ⚡",
            rows_spec=group_rows_spec,
            detail_line=detail_line,
            fallback_text=group_text,
            reply_markup=group_keyboard,
            language_line=detected_lang,
        )
        await asyncio.sleep(0.04)


# --- Non-Blocking Dispatch Consumer Queue ---
async def dispatch_consumer_loop(app):
    """Permanently drains the queue and sends messages instantly."""
    while True:
        try:
            item = await otp_dispatch_queue.get()
            allocation_info, target_number, otp_code, sender, msg_text = item

            msg_id = f"{target_number}_{otp_code}_{msg_text}"
            if len(seen_messages) > MAX_SEEN_SIZE:
                seen_messages.clear()
            if msg_id in seen_messages:
                otp_dispatch_queue.task_done()
                continue
            seen_messages.add(msg_id)

            user_chat_id = allocation_info["chat_id"]
            country_name = allocation_info["country"]
            flag_icon = allocation_info["flag"]
            user_fname = allocation_info.get("first_name", "User")

            dm_text = format_dm_otp_message(target_number, country_name, flag_icon)

            dm_keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"{otp_code}", copy_text=CopyTextButton(text=str(otp_code)), style=random_btn_style())]
            ])

            try:
                await app.bot.send_message(chat_id=user_chat_id, text=dm_text, parse_mode="Markdown", reply_markup=dm_keyboard)
            except Exception as e:
                logging.error(f"Error sending DM: {e}")

            if CHANNEL_CHAT_ID:
                masked_num = mask_phone_number(target_number)
                sender_label = (sender or "OTP").strip()
                country_label = (country_name or "Unknown").strip()
                flag_label = (flag_icon or "🌐").strip()
                code_label = str(otp_code or "").strip()
                sms_body = (msg_text or "").strip()

                col1_w = 8
                channel_table_block = "\n".join([
                    f"» {'NUMBER':<{col1_w}} | {masked_num}",
                    f"🌐 {'COUNTRY':<{col1_w}} | {flag_label} {country_label}",
                    f"❤ {'CODE':<{col1_w}} | {code_label}",
                ])
                channel_detail_line = format_otp_detail_line(sender_label, sms_body)
                detected_lang = detect_message_language(sms_body)
                channel_text = (
                    f"📢 *{sender_label} • OTP • RCV*\n"
                    f"```text\n{channel_table_block}\n```\n"
                    f"✅ `{channel_detail_line}`\n"
                    f"🌐 *Language:* `{detected_lang}`"
                )
                channel_keyboard = await build_channel_keyboard(app.bot, otp_code, include_bot_button=True)
                try:
                    consumer_rows_spec = [
                        ("»", "NUMBER", masked_num),
                        ("🌐", "COUNTRY", f"{flag_label} {country_label}"),
                        ("❤", "CODE", code_label),
                    ]
                    await _send_native_table_or_fallback(
                        bot=app.bot,
                        chat_id=CHANNEL_CHAT_ID,
                        header_title=f"📢 {sender_label} • OTP • RCV",
                        rows_spec=consumer_rows_spec,
                        detail_line=channel_detail_line,
                        fallback_text=channel_text,
                        reply_markup=channel_keyboard,
                        language_line=detected_lang,
                    )
                except Exception as err:
                    logging.error(f"Failed to post to channel: {err}")

            asyncio.create_task(
                forward_otp_to_groups(
                    app=app,
                    target_number=target_number,
                    country_name=country_name,
                    flag_icon=flag_icon,
                    sender=sender,
                    otp_code=otp_code,
                    msg_text=msg_text,
                )
            )

            asyncio.create_task(
                maybe_broadcast_db_range_country_alert(
                    app=app,
                    target_number=target_number,
                    country_name=country_name,
                    flag_icon=flag_icon,
                    sender=sender,
                    otp_code=otp_code,
                    msg_text=msg_text,
                )
            )

            otp_dispatch_queue.task_done()
        except Exception as e:
            logging.error(f"Error in consumer loop: {e}")
            await asyncio.sleep(0.1)


async def dispatch_otp(app, allocation_info, target_number, otp_code, sender, msg_text):
    """Pushes OTP details into the non-blocking queue instantly."""
    await otp_dispatch_queue.put((allocation_info, target_number, otp_code, sender, msg_text))


# --- Global Checker Loops polling ZebraSMS and MK Network v3 ---
async def global_zebrasms_poller(app):
    """Polls ZebraSMS /publicapi/getupdate endpoint and dispatches messages to matching active allocations."""
    while True:
        try:
            if zebrasms_client and active_allocations:
                res = await zebrasms_client.get_updates()
                if isinstance(res, dict) and res.get("meta", {}).get("code") == 0:
                    rows = res.get("data", {}).get("rows", []) or []
                    for row in rows:
                        target_num = row.get("number") or ""
                        msg_text = row.get("message", "")
                        sender = row.get("sender", "UNKNOWN")
                        otp_code = extract_code(msg_text)

                        for alloc_key, info in list(active_allocations.items()):
                            if info.get("provider", "zebrasms") != "zebrasms":
                                continue
                            alloc_num = info.get("number") or ""
                            if alloc_num == target_num or alloc_num.replace("+", "") == target_num.replace("+", ""):
                                await dispatch_otp(app, info, target_num, otp_code, sender, msg_text)
                                active_allocations.pop(alloc_key, None)
        except Exception as e:
            logging.error(f"Error in ZebraSMS global poller: {e}")

        await asyncio.sleep(2.0)


async def global_mknetwork_poller(app):
    """Polls MK Network v3 /check/status in batches for active MK allocations and deduplicates by sms_id."""
    while True:
        try:
            if mknetwork_client and active_allocations:
                mk_entries = [
                    (alloc_key, info)
                    for alloc_key, info in list(active_allocations.items())
                    if info.get("provider") == "mknetwork" and info.get("request_id") is not None
                ]
                if mk_entries:
                    id_to_alloc = {int(info["request_id"]): (alloc_key, info) for alloc_key, info in mk_entries}
                    request_ids = list(id_to_alloc.keys())

                    for idx in range(0, len(request_ids), 100):
                        batch_ids = request_ids[idx:idx + 100]
                        res = await mknetwork_client.check_status(batch_ids)
                        if isinstance(res, dict) and res.get("meta", {}).get("code") == 200:
                            results = res.get("data", {}).get("results", []) or []
                            for item in results:
                                req_id = item.get("request_id")
                                status = (item.get("status") or "").lower()
                                target_num = item.get("number") or f"+{item.get('full_number', '')}"
                                match = id_to_alloc.get(int(req_id)) if req_id is not None else None
                                if not match:
                                    continue
                                alloc_key, info = match

                                if status in ("expired", "not_found"):
                                    active_allocations.pop(alloc_key, None)
                                    continue

                                messages = item.get("messages") or []
                                if messages:
                                    for m in messages:
                                        sms_id = str(m.get("sms_id") or "")
                                        if sms_id:
                                            if len(seen_mk_sms_ids) > MAX_SEEN_SIZE:
                                                seen_mk_sms_ids.clear()
                                            if sms_id in seen_mk_sms_ids:
                                                continue
                                            seen_mk_sms_ids.add(sms_id)
                                        m_text = m.get("full_sms") or m.get("message") or ""
                                        m_otp = str(m.get("otp_code") or extract_code(m_text))
                                        m_sender = str(m.get("sender") or info.get("service") or "MKNETWORK")
                                        await dispatch_otp(app, info, target_num, m_otp, m_sender, m_text)
                                elif status in ("success", "multiple"):
                                    full_sms = item.get("full_sms") or ""
                                    otp_val = str(item.get("otp_code") or extract_code(full_sms))
                                    sender_val = str(item.get("sender") or info.get("service") or "MKNETWORK")
                                    dedupe_key = f"{req_id}_{otp_val}_{full_sms}"
                                    if dedupe_key not in seen_mk_sms_ids:
                                        if len(seen_mk_sms_ids) > MAX_SEEN_SIZE:
                                            seen_mk_sms_ids.clear()
                                        seen_mk_sms_ids.add(dedupe_key)
                                        await dispatch_otp(app, info, target_num, otp_val, sender_val, full_sms)
        except Exception as e:
            logging.error(f"Error in MKNetwork global poller: {e}")

        await asyncio.sleep(3.5)


async def global_zenex_poller(app):
    """Polls Zenex Core API v4.0 /v1/numsuccess/info and dispatches OTP payloads to active Zenex allocations."""
    while True:
        try:
            if zenex_client and active_allocations:
                zenex_entries = [
                    (alloc_key, info)
                    for alloc_key, info in list(active_allocations.items())
                    if info.get("provider") == "zenex"
                ]
                if zenex_entries:
                    res = await zenex_client.get_numsuccess_info()
                    if isinstance(res, dict) and (res.get("meta", {}).get("code") == 200 or res.get("success") is True):
                        otp_rows = (res.get("data") or {}).get("otps") or []
                        for otp_item in otp_rows:
                            if not isinstance(otp_item, dict):
                                continue
                            raw_num = str(otp_item.get("number") or "")
                            num_digits = re.sub(r"\D", "", raw_num)
                            if not num_digits:
                                continue
                            msg_text = str(otp_item.get("otp") or "")
                            otp_code = extract_code(msg_text)
                            nid = str(otp_item.get("nid") or "")
                            dedupe_key = nid if nid else f"zenex_{num_digits}_{otp_code}_{msg_text}"

                            if dedupe_key in seen_mk_sms_ids:
                                continue

                            matched_any = False
                            for alloc_key, info in list(active_allocations.items()):
                                if info.get("provider") != "zenex":
                                    continue
                                alloc_digits = re.sub(r"\D", "", str(info.get("number") or ""))
                                if alloc_digits and alloc_digits == num_digits:
                                    matched_any = True
                                    sender_val = str(info.get("service") or otp_item.get("operator") or "ZENEX")
                                    target_num = info.get("number") or f"+{num_digits}"
                                    await dispatch_otp(app, info, target_num, otp_code, sender_val, msg_text)

                            if matched_any:
                                if len(seen_mk_sms_ids) > MAX_SEEN_SIZE:
                                    seen_mk_sms_ids.clear()
                                seen_mk_sms_ids.add(dedupe_key)
        except Exception as e:
            logging.error(f"Error in Zenex global poller: {e}")

        await asyncio.sleep(3.5)


async def fake_sms_generator_loop(app):
    while True:
        try:
            await asyncio.sleep(fake_otp_settings["interval"])
            if fake_otp_settings["enabled"] and CHANNEL_CHAT_ID:
                all_ranges = await get_live_and_managed_ranges()
                if all_ranges:
                    chosen_range = random.choice(all_ranges)
                    app_name = chosen_range["service"]
                    country_name = chosen_range["country"]
                    flag_icon = chosen_range["flag"]
                    range_prefix = re.sub(r"\D", "", chosen_range["range"])[:5]

                    simulated_num = f"+{range_prefix}{''.join([str(random.randint(0, 9)) for _ in range(6)])}"
                    otp = str(random.randint(100000, 999999))
                    msg_text = f"<#> {otp} is your {app_name} verification code."
                    masked_num = mask_phone_number(simulated_num)

                    sender_label = (app_name or "OTP").strip()
                    country_label = (country_name or "Unknown").strip()
                    flag_label = (flag_icon or "🌐").strip()
                    code_label = str(otp or "").strip()
                    col1_w = 8
                    fake_table_block = "\n".join([
                        f"» {'NUMBER':<{col1_w}} | {masked_num}",
                        f"🌐 {'COUNTRY':<{col1_w}} | {flag_label} {country_label}",
                        f"❤ {'CODE':<{col1_w}} | {code_label}",
                    ])
                    fake_detail_line = format_otp_detail_line(sender_label, msg_text)
                    detected_lang = detect_message_language(msg_text)
                    channel_text = (
                        f"📢 *{sender_label} • OTP • RCV*\n"
                        f"```text\n{fake_table_block}\n```\n"
                        f"✅ `{fake_detail_line}`\n"
                        f"🌐 *Language:* `{detected_lang}`"
                    )
                    channel_keyboard = await build_channel_keyboard(app.bot, otp, include_bot_button=True)
                    try:
                        fake_rows_spec = [
                            ("»", "NUMBER", masked_num),
                            ("🌐", "COUNTRY", f"{flag_label} {country_label}"),
                            ("❤", "CODE", code_label),
                        ]
                        await _send_native_table_or_fallback(
                            bot=app.bot,
                            chat_id=CHANNEL_CHAT_ID,
                            header_title=f"📢 {sender_label} • OTP • RCV",
                            rows_spec=fake_rows_spec,
                            detail_line=fake_detail_line,
                            fallback_text=channel_text,
                            reply_markup=channel_keyboard,
                            language_line=detected_lang,
                        )
                    except Exception as err:
                        logging.error(f"Failed to post simulated SMS: {err}")

                    fake_dm_targets = []
                    if ADMIN_ID:
                        fake_dm_targets.append(ADMIN_ID)
                    for alloc_item in active_allocations.values():
                        if alloc_item.get("chat_id") and alloc_item["chat_id"] not in fake_dm_targets:
                            fake_dm_targets.append(alloc_item["chat_id"])
                    fake_dm_text = format_dm_otp_message(simulated_num, country_name, flag_icon)
                    fake_dm_keyboard = InlineKeyboardMarkup([
                        [InlineKeyboardButton(f"{code_label}", copy_text=CopyTextButton(text=str(code_label)), style=random_btn_style())]
                    ])
                    for dm_uid in fake_dm_targets:
                        try:
                            await app.bot.send_message(
                                chat_id=dm_uid,
                                text=fake_dm_text,
                                parse_mode="Markdown",
                                reply_markup=fake_dm_keyboard,
                            )
                        except Exception as dm_err:
                            logging.debug(f"Fake SMS DM skipped/failed for {dm_uid}: {dm_err}")

                    asyncio.create_task(
                        forward_otp_to_groups(
                            app=app,
                            target_number=simulated_num,
                            country_name=country_name,
                            flag_icon=flag_icon,
                            sender=sender_label,
                            otp_code=code_label,
                            msg_text=msg_text,
                        )
                    )
        except Exception as e:
            logging.error(f"Error in fake SMS loop: {e}")


BUTTON_STYLES = ("success", "primary", "danger")


def random_btn_style() -> str:
    return random.choice(BUTTON_STYLES)


def get_main_keyboard():
    keyboard = [
        [
            KeyboardButton("📱 Get Number 🟢"),
            KeyboardButton("⚡ Active Engine ⚡"),
        ],
        [
            KeyboardButton("🌐 Live Feed 🔵"),
            KeyboardButton("🎁 Referrals 🟡"),
        ],
        [
            KeyboardButton("🔐 2FA Online 🟣"),
            KeyboardButton("🎧 Support Hub 🔴"),
        ],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)
async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_range"] = None
    (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_broadcast"] = False
    user_id = update.effective_user.id
    if ADMIN_ID != 0 and user_id != ADMIN_ID:
        await update.message.reply_text(f"⛔ **Access Denied:** Your Telegram ID `{user_id}` is not configured as admin.", parse_mode="Markdown")
        return

    keyboard = [
        [
            InlineKeyboardButton("🦓 ZebraSMS", callback_data="admin_prov_zebrasms", style=random_btn_style()),
            InlineKeyboardButton("🌐 MK Network", callback_data="admin_prov_mknetwork", style=random_btn_style()),
            InlineKeyboardButton("⚡ Zenex", callback_data="admin_prov_zenex", style=random_btn_style()),
        ],
        [
            InlineKeyboardButton("🧪 Toggle Fake SMS 🟠", callback_data="admin_toggle_fake", style=random_btn_style()),
            InlineKeyboardButton("📢 Broadcast Msg 🔵", callback_data="admin_broadcast", style=random_btn_style()),
        ]
    ]

    fake_status = "🟢 ON" if fake_otp_settings["enabled"] else "🔴 OFF"
    admin_msg = (
        f"🛠 **Admin Configuration Panel** 🛠\n\n"
        f"🧪 **Fake SMS Simulation:** {fake_status} (Interval: {fake_otp_settings['interval']}s)\n\n"
        f"👇 *Select a provider to manage ranges or toggle settings:*"
    )
    await update.message.reply_text(admin_msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))


async def admin_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    if ADMIN_ID != 0 and user_id != ADMIN_ID:
        await query.answer("Unauthorized action.", show_alert=True)
        return

    data = query.data

    if data.startswith("admin_prov_"):
        prov = data.replace("admin_prov_", "")
        prov_label = "Zenex" if prov == "zenex" else ("MK Network" if prov == "mknetwork" else "ZebraSMS")
        (context.user_data if isinstance(context.user_data, dict) else {})["admin_provider"] = prov
        managed_ranges = await asyncio.to_thread(db_get_managed_ranges, prov)

        ranges_text = "\n".join(
            [f"• {r['flag']} 🔹 **[{r['service']}]** {r['country']} (`{r['range']}`)" for r in managed_ranges]
        ) or "No active ranges configured."

        msg = (
            f"🛠 **Admin Panel: {prov_label}** 🛠\n\n"
            f"📋 **Current Active Ranges:**\n{ranges_text}\n\n"
            f"👇 *Manage ranges below:*"
        )
        keyboard = [
            [
                InlineKeyboardButton("➕ Add Range 🟢", callback_data=f"admin_add_{prov}", style=random_btn_style()),
                InlineKeyboardButton("🗑 Delete Range 🔴", callback_data=f"admin_del_select_{prov}", style=random_btn_style()),
            ],
            [
                InlineKeyboardButton("⚠️ Clear All 🟠", callback_data=f"admin_clear_{prov}", style=random_btn_style()),
                InlineKeyboardButton("🔙 Back", callback_data="admin_back_main", style=random_btn_style())
            ]
        ]
        await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    elif data == "admin_back_main":
        await query.answer()
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_range"] = None
        keyboard = [
            [
                InlineKeyboardButton("🦓 ZebraSMS", callback_data="admin_prov_zebrasms", style=random_btn_style()),
                InlineKeyboardButton("🌐 MK Network", callback_data="admin_prov_mknetwork", style=random_btn_style()),
            InlineKeyboardButton("⚡ Zenex", callback_data="admin_prov_zenex", style=random_btn_style()),
            ],
            [
                InlineKeyboardButton("🧪 Toggle Fake SMS 🟠", callback_data="admin_toggle_fake", style=random_btn_style()),
                InlineKeyboardButton("📢 Broadcast Msg 🔵", callback_data="admin_broadcast", style=random_btn_style()),
            ]
        ]
        fake_status = "🟢 ON" if fake_otp_settings["enabled"] else "🔴 OFF"
        admin_msg = (
            f"🛠 **Admin Configuration Panel** 🛠\n\n"
            f"🧪 **Fake SMS Simulation:** {fake_status} (Interval: {fake_otp_settings['interval']}s)\n\n"
            f"👇 *Select a provider to manage ranges or toggle settings:*"
        )
        await query.edit_message_text(admin_msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    elif data.startswith("admin_add_"):
        prov = data.replace("admin_add_", "")
        prov_label = "Zenex" if prov == "zenex" else ("MK Network" if prov == "mknetwork" else "ZebraSMS")
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_range"] = prov
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_broadcast"] = False
        await query.message.reply_text(
            f"✍ **Send configuration for {prov_label}:**\n\n`Service | Country | Range`\n👉 *Example:* `WhatsApp | Ivory Coast | 22501XXX`",
            parse_mode="Markdown",
        )
        await query.answer()

    elif data.startswith("admin_del_select_"):
        prov = data.replace("admin_del_select_", "")
        await query.answer()
        managed_ranges = await asyncio.to_thread(db_get_managed_ranges, prov)
        if not managed_ranges:
            await query.edit_message_text("❌ No active ranges found to delete.")
            return

        keyboard = [
            [InlineKeyboardButton(f"❌ Delete {r['flag']} {r['service']} ({r['range']}) 🔴", callback_data=f"admin_del_{r['service']}_{r['range']}", style=random_btn_style())]
            for r in managed_ranges
        ]
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data=f"admin_prov_{prov}", style=random_btn_style())])
        await query.edit_message_text(f"🗑 **Select range to delete:**", reply_markup=InlineKeyboardMarkup(keyboard))

    elif data.startswith("admin_del_"):
        parts = data.replace("admin_del_", "").split("_", 1)
        if len(parts) == 2:
            srv_to_del, range_to_del = parts[0], parts[1]
            await asyncio.to_thread(db_delete_specific_range, range_to_del, srv_to_del)
            invalidate_liveaccess_cache()
            await query.answer(f"Deleted {srv_to_del} range {range_to_del}", show_alert=True)
            await query.edit_message_text(f"✅ **Range `{range_to_del}` for service `{srv_to_del}` deleted.**", parse_mode="Markdown")
        else:
            await query.answer("Invalid delete target.", show_alert=True)

    elif data == "admin_toggle_fake":
        fake_otp_settings["enabled"] = not fake_otp_settings["enabled"]
        status_text = "Enabled 🟢" if fake_otp_settings["enabled"] else "Disabled 🔴"
        await query.answer(f"Fake SMS Simulator is now {status_text}", show_alert=True)
        await query.edit_message_text(f"🧪 **Fake SMS Simulation Status:** {status_text}")

    elif data == "admin_broadcast":
        await query.answer()
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_broadcast"] = True
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_range"] = None
        await query.message.reply_text("📢 **Send the message you wish to broadcast:**", parse_mode="Markdown")

    elif data.startswith("admin_clear_"):
        prov = data.replace("admin_clear_", "")
        await asyncio.to_thread(db_clear_managed_ranges, prov)
        invalidate_liveaccess_cache()
        await query.answer("Ranges cleared!", show_alert=True)
        await query.edit_message_text("🗑 **All configured ranges cleared.**")


async def _allocate_single_provider_number(provider: str, range_val: str) -> tuple[str, str, str | None, int | None] | None:
    """Requests one number from ZebraSMS or MK Network v3 and normalizes the result."""
    if provider == "mknetwork" and mknetwork_client:
        res = await mknetwork_client.get_number(range_val=range_val)
        if isinstance(res, dict) and res.get("meta", {}).get("code") == 200:
            row = res.get("data")
            if isinstance(row, list) and row:
                row = row[0]
            if isinstance(row, dict):
                num_val = row.get("number") or (f"+{row['full_number']}" if row.get("full_number") else None)
                req_id = row.get("request_id")
                country_val = row.get("country")
                if num_val:
                    alloc_key = f"mk_{req_id}" if req_id is not None else num_val
                    return alloc_key, num_val, country_val, int(req_id) if req_id is not None else None
        return None

    if provider == "zenex" and zenex_client:
        res = await zenex_client.get_number(range_val=range_val)
        if isinstance(res, dict) and (res.get("meta", {}).get("code") == 200 or res.get("success") is True):
            row = res.get("data")
            if isinstance(row, list) and row:
                row = row[0]
            if isinstance(row, dict):
                num_val = row.get("number") or row.get("copy") or (f"+{row['full_number']}" if row.get("full_number") else None)
                country_val = row.get("country")
                if num_val:
                    digits_only = re.sub(r"\D", "", str(num_val))
                    alloc_key = f"zenex_{digits_only}" if digits_only else str(num_val)
                    return alloc_key, str(num_val), country_val, None
        return None

    if zebrasms_client:
        res = await zebrasms_client.get_number(range_val=range_val)
        if isinstance(res, dict) and res.get("meta", {}).get("code") == 0:
            rows = res.get("data", {}).get("rows", []) or []
            if rows:
                row = rows[0]
                num_val = row.get("number")
                country_val = row.get("country")
                if num_val:
                    return num_val, num_val, country_val, None
    return None


async def user_provision_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await enforce_force_join(update, context):
        return

    query = update.callback_query
    data = query.data
    chat_id = query.message.chat_id

    if data.startswith("get_srv_"):
        await query.answer()
        selected_service = data.replace("get_srv_", "", 1)
        all_ranges = await get_live_and_managed_ranges()

        matching_ranges = [r for r in all_ranges if (r.get("display_service") or r["service"]) == selected_service]

        if not matching_ranges:
            await query.edit_message_text(f"⚠ No ranges found for service `{selected_service}`.", parse_mode="Markdown")
            return

        seen_countries = set()
        unique_country_ranges = []
        for r in matching_ranges:
            c_key = (r.get("country") or "").strip().lower()
            if c_key and c_key not in seen_countries:
                seen_countries.add(c_key)
                unique_country_ranges.append(r)

        country_buttons = [
            InlineKeyboardButton(
                f"{r['flag']} {r['country']}",
                callback_data=f"prov_{r.get('provider', 'zebrasms')}_{r['range']}", style=random_btn_style())
            for r in unique_country_ranges
        ]
        keyboard = [country_buttons[i:i + 2] for i in range(0, len(country_buttons), 2)]
        keyboard.append([InlineKeyboardButton("🔙 Back to Services", callback_data="back_to_services", style=random_btn_style())])

        await query.edit_message_text(
            f"🛠 *Selected Service:* `{selected_service}`\n\n👇 *Select Country / Active Range to allocate number:*",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    elif data == "back_to_services":
        await query.answer()
        all_ranges = await get_live_and_managed_ranges()
        services = sorted(list(set(
            r.get("display_service") or r["service"] for r in all_ranges if r.get("from_db") or is_allowed_social_sender(r.get("display_service") or r["service"])
        )))
        if not services:
            await query.edit_message_text("⚠ No active social media ranges available right now.", parse_mode="Markdown")
            return

        service_buttons = [
            InlineKeyboardButton(f"🛡️ {srv} 🟢", callback_data=f"get_srv_{srv}", style=random_btn_style())
            for srv in services
        ]
        keyboard = [service_buttons[i:i + 2] for i in range(0, len(service_buttons), 2)]
        await query.edit_message_text("📱 *Select a Service:*", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    elif data.startswith("prov_") or data.startswith("change_"):
        await query.answer()
        is_change = data.startswith("change_")
        clean_data = data.replace("change_", "", 1) if is_change else data.replace("prov_", "", 1)

        parts = clean_data.split("_", 1)
        chosen_provider = parts[0]
        selected_range = parts[1]

        if is_change:
            try:
                await query.message.delete()
            except Exception as e:
                logging.error(f"Error deleting old number message: {e}")

        all_ranges = await get_live_and_managed_ranges()
        matched_item = next(
            (r for r in all_ranges if r["range"] == selected_range and r.get("provider", "zebrasms") == chosen_provider),
            next((r for r in all_ranges if r["range"] == selected_range), {}),
        )

        c_name, flag_icon = auto_detect_country_and_flag(matched_item.get("country", ""), selected_range)

        loading_msg = await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏳ Requesting 2 fresh numbers for {flag_icon} range `{selected_range}`...",
            parse_mode="Markdown"
        )

        allocated_results = []
        await asyncio.sleep(0.2)
        raw_allocs = list(await asyncio.gather(
            _allocate_single_provider_number(chosen_provider, selected_range),
            _allocate_single_provider_number(chosen_provider, selected_range),
        ))
        if not any(raw_allocs):
            await asyncio.sleep(0.3)
            raw_allocs.append(await _allocate_single_provider_number(chosen_provider, selected_range))
        seen_nums = set()
        for entry in raw_allocs:
            if entry:
                alloc_key, num_val, row_country, req_id = entry
                if num_val and num_val not in seen_nums:
                    seen_nums.add(num_val)
                    allocated_results.append((alloc_key, num_val, row_country, req_id))

        if allocated_results:
            first_entry = allocated_results[0]
            target_country = first_entry[2] if first_entry[2] else matched_item.get("country", c_name)
            final_country_name, final_flag = auto_detect_country_and_flag(target_country, first_entry[1])

            rand_fname, rand_lname = generate_random_english_name()
            number_copy_buttons = []

            for alloc_key, allocated_num, row_country, req_id in allocated_results:
                if alloc_key and allocated_num:
                    num_c_name, num_flag = auto_detect_country_and_flag(
                        row_country if row_country else final_country_name,
                        allocated_num,
                    )
                    active_allocations[alloc_key] = {
                        "chat_id": chat_id,
                        "country": num_c_name,
                        "flag": num_flag,
                        "number": allocated_num,
                        "provider": chosen_provider,
                        "service": matched_item.get("display_service") or matched_item.get("service", "OTP"),
                        "request_id": req_id,
                        "first_name": rand_fname,
                    }
                    btn_flag = num_flag if (num_flag and num_flag != "🌐") else final_flag
                    flag_prefix = f"{btn_flag} " if (btn_flag and btn_flag != "🌐") else ""
                    number_copy_buttons.append(
                        [InlineKeyboardButton(f"{flag_prefix}{allocated_num}", copy_text=CopyTextButton(text=str(allocated_num)), style=random_btn_style())]
                    )

            msg = (
                f"✅ **Allocated ({len(allocated_results)}x)!**\n\n"
                f"👤 **First Name:** `{rand_fname}`\n"
                f"👤 **Last Name:** `{rand_lname}`"
            )

            action_row = [InlineKeyboardButton("🔄 Change 🟠", callback_data=f"change_{chosen_provider}_{selected_range}", style=random_btn_style())]
            safe_ch_url = _sanitize_button_url(CHANNEL_URL)
            if safe_ch_url:
                action_row.append(InlineKeyboardButton("OTP 📢", url=safe_ch_url, style=random_btn_style()))

            keyboard_layout = number_copy_buttons + [
                action_row,
                [InlineKeyboardButton("🔙", callback_data="back_to_services", style=random_btn_style())],
            ]
            keyboard = InlineKeyboardMarkup(keyboard_layout)

            allocated_msg = await loading_msg.edit_text(msg, parse_mode="Markdown", reply_markup=keyboard)

            asyncio.create_task(
                auto_delete_allocation_message(
                    context=context,
                    chat_id=chat_id,
                    message_id=allocated_msg.message_id,
                    alloc_key=first_entry[0]
                )
            )
        else:
            fallback_keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Try Again", callback_data=data, style=random_btn_style())],
                [InlineKeyboardButton("🔙 Back to Services", callback_data="back_to_services", style=random_btn_style())]
            ])
            await loading_msg.edit_text(
                f"❌ **Out of stock or API error hit.** Tap below to try again or choose another service.",
                parse_mode="Markdown",
                reply_markup=fallback_keyboard
            )

    elif data.startswith("refresh_2fa_"):
        secret = data.replace("refresh_2fa_", "")
        await query.answer("Refreshing 2FA code...")
        try:
            totp = pyotp.TOTP(secret)
            code = totp.now()
            remaining = 30 - (int(asyncio.get_event_loop().time()) % 30)
            refresh_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh Code", callback_data=f"refresh_2fa_{secret}", style=random_btn_style())]])
            await query.edit_message_text(f"🔐 *Generated 2FA Code*\n\n🔑 Code: `{code}`\n⏳ Valid for ~{remaining}s", parse_mode="Markdown", reply_markup=refresh_keyboard)
        except Exception:
            await query.edit_message_text("❌ Invalid 2FA secret key!")

    elif data.startswith("copy_otp_"):
        otp_val = data.replace("copy_otp_", "")
        await query.answer(f"OTP Copied: {otp_val}", show_alert=True)


# --- Force-Join System Helpers ---

async def _resolve_active_force_join_targets(bot) -> list[dict]:
    """
    Builds the active list of required channels and groups:
    1. Uses FORCE_JOIN_CHATS if configured.
    2. Otherwise automatically includes CHANNEL_CHAT_ID (with CHANNEL_URL) and all tracked groups
       that have an invite link or public username.
    """
    if FORCE_JOIN_CHATS:
        return list(FORCE_JOIN_CHATS)

    targets: list[dict] = []
    seen_cids: set = set()

    if CHANNEL_CHAT_ID:
        url = CHANNEL_URL if (CHANNEL_URL and CHANNEL_URL != "https://t.me/") else ""
        title = "Official OTP Channel"
        if not url:
            try:
                chat_obj = await bot.get_chat(CHANNEL_CHAT_ID)
                title = chat_obj.title or title
                if getattr(chat_obj, "username", None):
                    url = f"https://t.me/{chat_obj.username}"
                elif getattr(chat_obj, "invite_link", None):
                    url = chat_obj.invite_link
            except Exception as e:
                logging.debug(f"Could not resolve CHANNEL_CHAT_ID invite link: {e}")
        if url:
            targets.append({"chat_id": CHANNEL_CHAT_ID, "url": url, "title": title})
            seen_cids.add(CHANNEL_CHAT_ID)

    for gid in await asyncio.to_thread(db_get_all_groups):
        if not gid or gid in seen_cids:
            continue
        try:
            chat_obj = await bot.get_chat(gid)
            title = chat_obj.title or "Official Group"
            url = ""
            if getattr(chat_obj, "username", None):
                url = f"https://t.me/{chat_obj.username}"
            elif getattr(chat_obj, "invite_link", None):
                url = chat_obj.invite_link
            else:
                try:
                    url = await bot.export_chat_invite_link(gid)
                except Exception:
                    url = ""
            if url:
                targets.append({"chat_id": gid, "url": url, "title": title})
                seen_cids.add(gid)
        except Exception as e:
            logging.debug(f"Skipping group {gid} in force-join resolution: {e}")

    return targets


async def get_missing_force_join_chats(bot, user_id: int) -> list[dict]:
    """Returns required channels/groups that user_id has not joined yet."""
    if ADMIN_ID != 0 and user_id == ADMIN_ID:
        return []

    targets = await _resolve_active_force_join_targets(bot)
    if not targets:
        return []

    missing: list[dict] = []
    for item in targets:
        chat_id = item["chat_id"]
        try:
            member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
            status = getattr(member, "status", "")
            is_restricted_member = status == "restricted" and bool(getattr(member, "is_member", False))
            if status not in FORCE_JOIN_ALLOWED_STATUSES and not is_restricted_member:
                missing.append(item)
        except (BadRequest, Forbidden) as e:
            logging.warning(f"[force-join] Membership check failed for chat={chat_id}, user={user_id}: {e}")
            missing.append(item)
        except Exception as e:
            logging.error(f"[force-join] Unexpected error checking chat={chat_id}, user={user_id}: {e}")
    return missing


def build_force_join_keyboard(missing_chats: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for item in missing_chats:
        safe_u = _sanitize_button_url(item.get("url"))
        if safe_u:
            rows.append([InlineKeyboardButton(f"📢 Join {item['title']}", url=safe_u, style=random_btn_style())])
    rows.append([InlineKeyboardButton("✅ I Have Joined / Verify", callback_data="verify_force_join", style=random_btn_style())])
    return InlineKeyboardMarkup(rows)


async def enforce_force_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Checks force-join requirement for private chats.
    Returns True if user has joined all required channels & groups, False if blocked.
    """
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.type != "private":
        return True

    missing = await get_missing_force_join_chats(context.bot, user.id)
    if not missing:
        return True

    prompt_text = (
        "🔒 **Access Locked — Join Required Channels & Groups**\n\n"
        "You must join all available channels and groups below before using this bot.\n\n"
        "👇 *Tap each button to join, then tap* **✅ I Have Joined / Verify**:"
    )
    kb = build_force_join_keyboard(missing)

    if update.callback_query:
        await update.callback_query.answer("⚠️ Please join all required channels & groups first!", show_alert=True)
        try:
            await update.callback_query.message.edit_text(
                prompt_text,
                parse_mode="Markdown",
                reply_markup=kb,
            )
        except Exception:
            await context.bot.send_message(
                chat_id=chat.id,
                text=prompt_text,
                parse_mode="Markdown",
                reply_markup=kb,
            )
    elif update.message:
        await update.message.reply_text(
            prompt_text,
            parse_mode="Markdown",
            reply_markup=kb,
        )
    return False


async def verify_force_join_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    missing = await get_missing_force_join_chats(context.bot, user.id)
    if missing:
        await query.answer("❌ You still haven't joined all required channels & groups!", show_alert=True)
        prompt_text = (
            "🔒 **Access Locked — Join Required Channels & Groups**\n\n"
            "You still need to join the remaining channels/groups below:\n\n"
            "👇 *Join them all, then tap* **✅ I Have Joined / Verify**:"
        )
        try:
            await query.message.edit_text(
                prompt_text,
                parse_mode="Markdown",
                reply_markup=build_force_join_keyboard(missing),
            )
        except Exception:
            pass
        return

    await query.answer("✅ Verified! Welcome!", show_alert=False)
    user_name = user.first_name or "User"
    asyncio.create_task(asyncio.to_thread(db_add_user, user.id))
    try:
        await query.message.delete()
    except Exception:
        pass
    welcome_msg = (
        f"✅ **Verification Successful!**\n\n"
        f"👋 *ANU PREMIUM OTP BOT*\n\n"
        f"Welcome, *{user_name}*! 👋\n\n"
        f"Need help or want to add a working number? Contact support: {SUPPORT_USERNAME}"
    )
    await context.bot.send_message(
        chat_id=query.message.chat_id,
        text=welcome_msg,
        parse_mode="Markdown",
        reply_markup=get_main_keyboard(),
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_range"] = None
    (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_broadcast"] = False
    (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_2fa"] = False
    user_id = update.effective_user.id
    user_name = update.effective_user.first_name or "User"
    asyncio.create_task(asyncio.to_thread(db_add_user, user_id))

    if not await enforce_force_join(update, context):
        return

    welcome_msg = (
        f"👋 *ANU PREMIUM OTP BOT*\n\n"
        f"Welcome, *{user_name}*! 👋\n\n"
        f"Need help or want to add a working number? Contact support: {SUPPORT_USERNAME}"
    )
    await update.message.reply_text(welcome_msg, parse_mode="Markdown", reply_markup=get_main_keyboard())


async def handle_group_chat_tracking(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Automatically tracks group/supergroup chat IDs for country broadcasts."""
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup"):
        asyncio.create_task(asyncio.to_thread(db_add_group, chat.id))


async def handle_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    chat = update.effective_chat
    user_chat_id = chat.id
    if chat and chat.type in ("group", "supergroup"):
        asyncio.create_task(asyncio.to_thread(db_add_group, chat.id))
    else:
        asyncio.create_task(asyncio.to_thread(db_add_user, user_chat_id))
        if not await enforce_force_join(update, context):
            return

    if (context.user_data if isinstance(context.user_data, dict) else {}).get("waiting_for_broadcast"):
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_broadcast"] = False
        all_users = await asyncio.to_thread(db_get_all_users) or [user_chat_id]
        status_msg = await msg.reply_text(f"⏳ Sending broadcast to {len(all_users)} users...")

        success, failed = 0, 0
        header = "📢 ANNOUNCEMENT 📢\n\n"

        for uid in all_users:
            try:
                if msg.text:
                    orig_entities = list(msg.entities or ())
                    shifted_entities = [
                        e for e in (
                            type(ent)(
                                offset=ent.offset + len(header),
                                length=ent.length,
                                type=ent.type,
                                url=ent.url,
                                user=ent.user,
                                language=ent.language,
                                custom_emoji_id=ent.custom_emoji_id,
                            )
                            for ent in orig_entities
                        )
                    ]
                    await context.bot.send_message(
                        chat_id=uid,
                        text=f"{header}{msg.text}",
                        entities=shifted_entities,
                        reply_markup=msg.reply_markup,
                    )
                else:
                    await msg.copy(
                        chat_id=uid,
                        caption=f"{header}{msg.caption}" if msg.caption else None,
                        caption_entities=(
                            [
                                type(ent)(
                                    offset=ent.offset + len(header),
                                    length=ent.length,
                                    type=ent.type,
                                    url=ent.url,
                                    user=ent.user,
                                    language=ent.language,
                                    custom_emoji_id=ent.custom_emoji_id,
                                )
                                for ent in (msg.caption_entities or ())
                            ]
                            if msg.caption
                            else None
                        ),
                        reply_markup=msg.reply_markup,
                    )
                success += 1
            except Exception as e:
                logging.error(f"Broadcast failed for user {uid}: {e}")
                failed += 1

        await status_msg.edit_text(
            f"✅ **Broadcast Completed!**\nSuccessful: `{success}`\n❌ Failed: `{failed}`",
            parse_mode="Markdown",
        )
        return

    text = msg.text.strip() if msg.text else ""

    menu_buttons = ("Get Number", "Active Engine", "Live Feed", "Referrals", "My Profile", "2FA Online", "Support Hub")
    if any(btn in text for btn in menu_buttons):
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_range"] = None
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_2fa"] = False

    if (context.user_data if isinstance(context.user_data, dict) else {}).get("waiting_for_2fa"):
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_2fa"] = False
        secret_key = text.strip().replace(" ", "")
        try:
            totp = pyotp.TOTP(secret_key)
            code = totp.now()
            remaining = 30 - (int(asyncio.get_event_loop().time()) % 30)
            refresh_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh Code", callback_data=f"refresh_2fa_{secret_key}", style=random_btn_style())]])
            await msg.reply_text(f"🔐 *Generated 2FA Code*\n\n🔑 Code: `{code}`\n⏳ Valid for ~{remaining}s", parse_mode="Markdown", reply_markup=refresh_keyboard)
        except Exception:
            await msg.reply_text("❌ Invalid 2FA secret key!", reply_markup=get_main_keyboard())
        return

    if (context.user_data if isinstance(context.user_data, dict) else {}).get("waiting_for_range"):
        prov = (context.user_data if isinstance(context.user_data, dict) else {}).get("waiting_for_range")

        if text.count("|") != 2:
            await msg.reply_text("⚠️ **Format Error!** Use: `Service | Country | Range`", parse_mode="Markdown")
            return

        parts = [p.strip() for p in text.split("|")]
        service = parts[0]
        country = parts[1]
        range_val = parts[2]

        c_name, detected_flag = auto_detect_country_and_flag(country, range_val)

        saved_ok = await asyncio.to_thread(db_add_managed_range, service, c_name, detected_flag, range_val, prov)
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_range"] = None
        invalidate_liveaccess_cache()
        await get_live_and_managed_ranges(force_refresh=True)

        if saved_ok:
            await msg.reply_text(
                f"✅ **Successfully saved range!**\n📌 Service: `{service}`\n{detected_flag} Country: `{c_name}`\n🔢 Range: `{range_val}`",
                parse_mode="Markdown",
                reply_markup=get_main_keyboard(),
            )
        else:
            await msg.reply_text(
                "❌ **Failed to save range to database.** Check Supabase configuration or logs.",
                parse_mode="Markdown",
                reply_markup=get_main_keyboard(),
            )
        return

    if "Get Number" in text:
        all_ranges = await get_live_and_managed_ranges()
        services = sorted(list(set(
            r.get("display_service") or r["service"] for r in all_ranges if r.get("from_db") or is_allowed_social_sender(r.get("display_service") or r["service"])
        )))
        if not services:
            await msg.reply_text("⚠ No active social media ranges available right now.", parse_mode="Markdown")
            return

        service_buttons = [
            InlineKeyboardButton(f"🛡️ {srv} 🟢", callback_data=f"get_srv_{srv}", style=random_btn_style())
            for srv in services
        ]
        keyboard = [service_buttons[i:i + 2] for i in range(0, len(service_buttons), 2)]
        await msg.reply_text("📱 *Select a Service:*", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))

    elif "Active Engine" in text:
        await msg.reply_text("⚡ Active delivery engines are online and ready.", parse_mode="Markdown")

    elif "Live Feed" in text:
        await msg.reply_text("📭 Live feed monitor active.", parse_mode="Markdown")

    elif "Referrals" in text:
        bot_username = (await context.bot.get_me()).username
        await msg.reply_text(f"🎁 **Referral Link:**\n🔗 `https://t.me/{bot_username}?start={user_chat_id}`", parse_mode="Markdown")

    elif "My Profile" in text:
        user_nums = [info.get("number") for n, info in active_allocations.items() if info["chat_id"] == user_chat_id]
        nums_text = "\n".join([f"• `{num}`" for num in user_nums]) if user_nums else "None"
        await msg.reply_text(f"👤 **User Profile**\n\n🆔 ID: `{user_chat_id}`\n📱 Active Numbers:\n{nums_text}", parse_mode="Markdown")

    elif "2FA Online" in text:
        (context.user_data if isinstance(context.user_data, dict) else {})["waiting_for_2fa"] = True
        await msg.reply_text("🔐 **Send your 2FA Secret Key below:**", parse_mode="Markdown")

    elif "Support Hub" in text:
        await msg.reply_text(f"🎧 **Support Hub**\n\nContact support agent directly {SUPPORT_USERNAME}", parse_mode="Markdown")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Exception) and "Conflict" in str(context.error):
        logging.warning("Telegram getUpdates conflict detected. Ensure only one bot instance is running.")
        return
    if isinstance(context.error, BadRequest) and "url" in str(context.error).lower():
        logging.warning(f"Invalid inline button URL skipped: {context.error}")
        return
    logging.error("Unhandled exception while handling update:", exc_info=context.error)


_cached_bot_username: str | None = None


async def get_cached_bot_username(bot) -> str:
    global _cached_bot_username
    if not _cached_bot_username:
        me = await bot.get_me()
        _cached_bot_username = (me.username or "").lstrip("@")
    return _cached_bot_username


async def _start_background_workers(application) -> None:
    await asyncio.sleep(1.0)
    await get_cached_bot_username(application.bot)
    application.create_task(dispatch_consumer_loop(application))
    application.create_task(global_zebrasms_poller(application))
    application.create_task(global_mknetwork_poller(application))
    application.create_task(global_zenex_poller(application))
    application.create_task(fake_sms_generator_loop(application))
    application.create_task(liveaccess_auto_refresh_loop())


async def post_init(application):
    asyncio.create_task(_start_background_workers(application))


# --- Main Execution ---

if __name__ == "__main__":
    keep_alive()
    print("Keep-alive HTTP server started.")

    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).post_init(post_init).build()

    app.add_error_handler(error_handler)

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("test_sms", cmd_test_sms))

    app.add_handler(CallbackQueryHandler(verify_force_join_callback, pattern="^verify_force_join$"))
    app.add_handler(CallbackQueryHandler(admin_callback_handler, pattern="^admin_"))
    app.add_handler(CallbackQueryHandler(user_provision_callback_handler, pattern="^(get_srv_|back_to_services|prov_|change_|refresh_2fa_|copy_otp_)"))

    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.StatusUpdate.ALL, handle_group_chat_tracking))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_text_messages))

    print("🤖 Bot running with high-concurrency ZebraSMS + MK Network v3 integration...")
    app.run_polling(drop_pending_updates=True)
