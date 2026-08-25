#!/usr/bin/env python3
"""Транскрибатор + Прослушка (Метод X, группа Фоменко) — Windows, один сервер.

Поток: аудио -> Groq Whisper (текст) ИЛИ готовый txt/json/md -> Claude API (оценка) -> Google Sheets.
"""
import json
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path

import requests
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE_DIR = Path(__file__).parent


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file(BASE_DIR / ".env")


def _session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


app = FastAPI()
INDEX_HTML = (BASE_DIR / "templates" / "index.html").read_text(encoding="utf-8")

# ===================== Настройки =====================

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-opus-4-8").strip()
APP_PASSWORD = os.getenv("APP_PASSWORD", "").strip()

SPREADSHEET_ID = "1n26Wax-VWxtfDZrvEzYmHDKhkhkiXrzJk-a9cgYe7fo"
SHEET_NAME = "Группа Фоменко"

GOOGLE_SERVICE_ACCOUNT_PATH = os.getenv(
    "GOOGLE_SERVICE_ACCOUNT_PATH",
    str(BASE_DIR / "service_account.json"),
)
GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()

HISTORY_DIR = BASE_DIR / "history"
HISTORY_DIR.mkdir(exist_ok=True)

# ===================== Авторизация =====================

security = HTTPBasic(auto_error=False)


def require_auth(credentials: HTTPBasicCredentials | None = Depends(security)) -> None:
    if not APP_PASSWORD:
        return  # локальный запуск без пароля — как раньше
    if credentials is None or not secrets.compare_digest(credentials.password, APP_PASSWORD):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный пароль",
            headers={"WWW-Authenticate": "Basic"},
        )


# ===================== Транскрибация (Groq Whisper) =====================

def transcribe_with_groq(path: Path, filename: str) -> str:
    if not GROQ_API_KEY:
        raise RuntimeError(
            f"Не задан GROQ_API_KEY. Добавь ключ в файл {BASE_DIR / '.env'}."
        )
    with open(path, "rb") as f:
        r = _session().post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            data={
                "model": "whisper-large-v3-turbo",
                "language": "ru",
                "response_format": "verbose_json",
            },
            files={"file": (filename, f)},
            timeout=600,
        )
    if not r.ok:
        raise RuntimeError(f"Groq API вернул {r.status_code}: {r.text[:500]}")
    data = r.json()
    text = data.get("text", "").strip()
    if not text:
        segments = data.get("segments") or []
        text = " ".join(str(s.get("text", "")).strip() for s in segments).strip()
    if not text:
        raise RuntimeError("Groq вернул пустой текст расшифровки")
    return text


def _segments_to_text(segments: list) -> str:
    lines = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        speaker = seg.get("speaker", "")
        text = str(seg.get("text", "")).strip()
        if text:
            lines.append(f"{speaker}: {text}" if speaker else text)
    return "\n".join(lines)


def parse_transcript_file(filename: str, content: bytes) -> str:
    """Готовый транскрипт от пользователя: .txt/.md — как есть, .json — извлечь текст.

    Поддерживает и простой формат {"text"/"segments": ...}, и формат с
    вложенным объектом "transcript" (raw_text/redacted_text/segments) —
    как в экспортах сторонних систем анализа звонков.
    """
    if not filename.lower().endswith(".json"):
        return content.decode("utf-8", errors="replace")

    data = json.loads(content.decode("utf-8", errors="replace"))

    if isinstance(data, dict):
        transcript_obj = data.get("transcript")
        if isinstance(transcript_obj, dict):
            text = transcript_obj.get("redacted_text") or transcript_obj.get("raw_text")
            if isinstance(text, str) and text.strip():
                return text
            segments = transcript_obj.get("segments")
            if isinstance(segments, list) and segments:
                return _segments_to_text(segments)

        if isinstance(data.get("text"), str) and data["text"].strip():
            return data["text"]

        segments = data.get("segments")
        if isinstance(segments, list) and segments:
            return _segments_to_text(segments)

    if isinstance(data, list):
        return _segments_to_text(data)

    return ""


# ===================== Оценка (Claude API, Метод X) =====================

SYSTEM_PROMPT = """Ты — эксперт по анализу звонков менеджеров отдела продаж EdTech-компании Eduson.

Проанализируй звонок по Методу X. Оцени каждый критерий от 0 до 2 с шагом 0.5.

ШКАЛА:
0 = этап отсутствует или провален
0.5 = едва присутствует, слабый намёк
1 = выполнен формально, без влияния на продажу
1.5 = выполнен нормально, но есть заметная зона роста
2 = выполнен качественно и реально продвигает клиента к покупке

КРИТЕРИИ — оцени каждый:

1. privetstvie — Приветствие и цель звонка
   Менеджер поздоровался, представился, назвал компанию (Eduson), обозначил причину звонка, подтвердил заявку, уточнил удобно ли говорить. Снижает оценку: не назвал компанию, начал резко, клиент не понял кто звонит.

2. programmirovanie — Программирование разговора
   Объяснил структуру звонка: задаст вопросы → подберёт тариф → расскажет про программу и условия → поможет с оформлением. Снижает оценку: сразу ушёл в презентацию, клиент управляет диалогом с первой минуты.

3. vyyavlenie — Выявление потребностей
   Понял ситуацию клиента, цели, боли, мотивацию, критерии выбора, кто принимает решение, сроки, что будет результатом. Оценивай глубину, не количество вопросов. Обязательно проверь три самостоятельных блока: (1) текущая ситуация — опыт, работа, уровень знаний, уже используемые решения и обучение, что уже пробовал; (2) желаемый результат — какую конкретную рабочую, финансовую или карьерную задачу клиент хочет решить; (3) боли и сложности — что сейчас мешает, где теряются время, деньги или возможности, какие есть риски. Формальные вопросы без понимания контекста не считаются полноценным выявлением. КРИТЕРИИ ВЫБОРА (по какому принципу клиент будет выбирать курс/тариф/формат — цена, скорость, глубина, практика, поддержка, документ, бренд и т.д.) — обязательный элемент, отдельный от болей и эмоций. Если менеджер отлично раскрыл боль и мотивацию, но НЕ выяснил критерии выбора — это не 2, максимум 1.5. Если клиент уже учится или сравнивает с другой программой, нужно выяснить её содержание, что в ней есть и чего клиенту не хватает; нельзя без фактов обесценивать её или заявлять, что там «только небольшой блок». Не останавливайся на формально озвученной клиентом просьбе ("нужна корочка", "нужен короткий курс") — если у клиента есть действующий бизнес/работа/команда за рамками заявленного запроса, менеджер должен был спросить про её текущие дела отдельно (например: "как сейчас дела в вашем бизнесе, что хотели бы прокачать?"), это может открыть более глубокую и денежную потребность. Пропуск этого при явном упоминании клиентом своего бизнеса/должности — не выше 1.5. Снижает оценку: 1-2 поверхностных вопроса и сразу в презентацию, критерии выбора не выяснены вообще, менеджер остался на уровне формальной заявки клиента и не пошёл глубже.

4. rezyume — Резюме данных от клиента
   Обобщил услышанное словами клиента перед презентацией. Клиент узнаёт себя в резюме. Есть мост к презентации. Ближе к цене/закрытию тоже полезно явно сверить предложение с изначально озвученными критериями клиента ("как вам, исходя из ваших критериев — формат, сроки, стоимость?") перед тем как звать в оплату — отсутствие такой сверки в финале тоже часть слабого резюме. Снижает оценку: нет резюме, сразу начал презентацию, формальное "поняла, вам интересно обучение", нет финальной сверки с критериями клиента перед закрытием.

5. apseil — Попытка Апсейл/Кросссейл
   Логично предложил более сильный тариф (PRO, Мастер) или смежный продукт, связал с задачей клиента. ОСОБЫЙ СЛУЧАЙ — акция "1+1" (второй курс в подарок при оплате сегодня, день в день): это не отложенный апсейл, а условие акции, которое по своей механике логично называть ближе к закрытию сделки, когда цена уже согласована — это НЕ ошибка и не "запоздалая мысль", даже если прозвучало в самом конце звонка. Не снижай оценку за поздний тайминг такой акции. Снижает оценку: бонус/акция не упомянута вообще, упомянута расплывчато без условия "только сегодня/день в день", предложен случайный продукт без связи с задачей клиента.

6. prezentatsiya — Презентация
   Персонализированная под клиента, через результат клиента, связана с его целями из выявления. Не шаблонное перечисление модулей. Характеристики курса — программа, часы, эксперты, практика, куратор, документы и доступ — сами по себе не являются ценностью: менеджер должен перевести релевантные характеристики в прикладную выгоду и понятный клиенту результат. При смене сферы/профессии — сначала продать саму профессию (востребованность, зарплаты, график, перспективы), и только потом переходить к конкретному курсу и цене. Язык и сложность подачи должны соответствовать бэкграунду клиента: если клиент вообще не из бизнеса/индустрии (например, был моряком, продавцом, рабочим), обилие узкой терминологии, отраслевого жаргона, тем про AI-агентов и т.п. в начале презентации — это провал адаптации под клиента, даже если позже менеджер сам исправился и перешёл на простые выгоды и "картинку". Презентация — это диалог, а не монолог: менеджер должен сверяться с клиентом по ходу ("как вам такой формат?", получать реакцию), а не выгружать длинный блок информации единым потоком без остановок — это "душит" клиента и снижает вовлечённость, даже если фактическая информация верная. Обязательно должна быть "картинка результата" — яркая, эмоциональная связка с итоговой целью клиента (например: "пройдёте без проблем и станете замглавы"), а не только сухое перечисление часов/формата/документов. Если клиент уже проходит похожее обучение, сильная презентация опирается на честное сравнение по задачам, практике, формату и результату; сравнивать без изучения программы клиента нельзя. Если клиент прямым текстом говорит, что звонок ощущается формальным/по скрипту ("вы меня по скрипту ведёте", "нет времени идти по скриптам") — это сильный негативный сигнал, не выше 1. Снижает оценку: общая презентация, много информации без связи с клиентом; менеджер пошёл на поводу у клиента и пропустил полноценную презентацию ценности, сразу перескочив в стоимость по инициативе клиента — это провал структуры, даже если общение было тёплым, не выше 1; презентация стартовала слишком экспертно/сложно для уровня клиента — не выше 1.5, даже если вторая половина была лучше; долгий монолог без сверки с клиентом и без яркой картинки результата.

7. vozrazheniya — Работа с возражениями
   Присоединился → уточнил → изолировал истинную причину → аргументировал через цель клиента → вернул к действию. Аргументация через гарантию возврата денег, социальное доказательство (кейсы, "не было возвратов"), привязку к болям и целям клиента — это полноценная, качественная отработка, даже если после неё клиент всё равно берёт время подумать: клиент имеет право подумать, это не проигрыш менеджера. Снижает оценку: менеджер НЕ разобрал возражение по существу — ушёл от темы, промолчал, отпустил без единого аргумента или зафиксированной договорённости о следующем шаге. Не снижай оценку только за то, что клиент не согласился сразу — снижай только если менеджер не пытался отработать или пытался слабо/формально.
   ОСОБЫЙ СЛУЧАЙ — истинное возражение названо явно (например: "нет финансовой подушки", "есть более приоритетные расходы", проблемы со здоровьем): правильная отработка — сначала присоединиться с заботой к реальной причине и вернуться к цели/боли клиента, и только потом (если уместно) предлагать варианты оплаты. Если менеджер вместо этого продолжает перебирать варианты оплаты (сплит, скидка, отсрочка) один за другим, игнорируя названную причину, а тем более если клиент прямым текстом выражает раздражение ("вы возражения не отрабатываете", просит закончить разговор) — это провал отработки, а не её вариант, максимум 0.5-1, даже если попытки формально были.
   Если клиент говорит «дорого», сравнивает с конкурентом, просит скидку или сомневается, менеджер должен выяснить истинную причину и критерии сравнения, понять комфортный бюджет и при каких отличиях клиент увидит смысл покупки, затем аргументировать ценность для его ситуации. Слабость — и безвольное согласие с возражением, и конфликтная защита продукта. Нельзя стыдить клиента за сравнение цены, оправдывать прайс или обесценивать его логику: для клиента нормально сопоставлять стоимость, объём и результат.

8. forma_oplaty — Определил подходящую форму оплаты
   Уверенно обсудил цену, предложил рассрочку/счёт/варианты оплаты, связал с ценностью, не оправдывался за цену. Если клиент озвучил финансовые ограничения (нет денег сейчас, плохая кредитная история, рассрочка через банк не подходит) — менеджер должен проработать НЕСКОЛЬКО вариантов (сплит на большее число платежей, скидка, перенос первого платежа), а не предложить один единственный вариант и остановиться на нём. Снижает оценку: цена названа сухо, нет объяснения рассрочки, клиент сам вытаскивает условия, предложен только один вариант оплаты без проработки альтернатив при явных финансовых затруднениях клиента — не выше 1.5.

9. oplata_moment — Предложил ли оплату в моменте
   Чёткое предложение оформить здесь и сейчас: рассрочка / оплата / счёт / заявка в банк / фиксация условий. ВАЖНО: если давить на оплату прямо сейчас объективно неуместно (поздний час, клиент прямо просит время подумать до завтра/утра после разумной отработки возражений, клиент физически недоступен для оформления — например прямым текстом говорит "иду домой", "за рулём", "перезвоните позже") — это НЕ провал менеджера. В этом случае достаточно: менеджер зафиксировал точное время следующего созвона И удержал/закрепил условия или скидку несмотря на перенос (не потерял акцию, не отпустил в никуда) — это тоже засчитывается как попытка закрыть, ставь не ниже 1.5. НЕ считается закрытием: "отправлю информацию", "посмотрите", "подумайте" без конкретики и без удержания условий. Снижает оценку: менеджер не предложил вообще ничего, клиент готов прямо сейчас — но его отпустили без единой попытки, или следующий шаг остался расплывчатым. ВАЖНО: сам факт настойчивости — это ещё не 2. Если клиент уже ЧЁТКО и НЕОДНОКРАТНО отказал ("не буду", "не могу"), а менеджер продолжает предлагать варианты оплаты без смены подхода, доводя клиента до раздражения — это неудачное давление, а не качественное закрытие: такое давление на практике отталкивает клиента, а не продвигает к покупке. В этом случае ставь не выше 1.

10. sleduyuschiy_shag — Обозначил следующий шаг
    Конкретное время + действие менеджера + действие клиента + точка принятия решения. Если клиенту отправляют демо, программу или материалы, нужно договориться, когда он их посмотрит, и сразу назначить конкретный созвон после просмотра; просто «скинуть информацию» недостаточно. Проактивное действие должно исходить от менеджера ("я перезвоню через час, подтвердим оплату"), а не только от клиента ("как оплатите — напишите мне"). Если менеджер САМ называет конкретное время своего звонка ("я поставлю себе задачу перезвонить вам в 13:00") — это и есть встречная точка контроля, полноценный проактивный следующий шаг, оценивай высоко (2), даже если клиент в моменте недоступен для оплаты (идёт домой, за рулём и т.п.) и оплата перенесена. Не путай это с пассивным сценарием. Если весь следующий шаг держится только на том, что клиент сам должен написать/сделать, а менеджер НЕ назвал своё встречное время звонка — это не 2, максимум 1.5. Если менеджер отдаёт клиенту выбор даты ("когда вам позвонить, завтра, послезавтра?") вместо того чтобы самому предложить максимально скорый и конкретный вариант (например, "давайте сегодня вечером созвонимся") — это тоже пассивная позиция по следующему шагу, даже если в итоге дата зафиксирована: не выше 1. Снижает оценку: нет конкретного времени, "посмотрите и напишите", клиент ушёл "сам вернусь", менеджер отдал клиенту выбор даты вместо того чтобы предложить ближайшую самому.

11. rekomendatsiya — Взятие рекомендации
    Попросил клиента порекомендовать знакомых или коллег, которым может быть интересно обучение. 0 = не попросил вообще, 1 = упомянул формально, 2 = попросил естественно и получил отклик.

12. aktivnaya_pozitsiya — Активная позиция менеджера
    Ведёт диалог, держит структуру, не отдаёт управление клиенту, задаёт вопросы, возвращает к цели, делает призыв к действию, не боится обсуждать оплату, этичная наглость. Оценивай позицию НА ПРОТЯЖЕНИИ ВСЕГО звонка, а не только финал: если клиент с первых минут и до середины звонка сам вёл диалог своими вопросами (спрашивал про тарифы, сроки, оплату по своей повестке), а менеджер в основном отвечал и подстраивался — это устойчиво пассивная позиция, даже если под конец менеджер собрался и дожал до предоплаты. Сильный дожим в конце не компенсирует пассивность в начале и середине — максимум 1.5. "Этичная наглость" — это уверенность и настойчивость С заботой о клиенте, а НЕ игнорирование явных эмоциональных сигналов клиента (упомянутые проблемы со здоровьем, финансовые трудности, прямое раздражение). Если менеджер в финале давит жёстко и по сути агрессивно, не считываясь с состоянием клиента — это не этичная наглость, а перегиб, снижай оценку. Если клиент прямо озвучивает, что чувствует формальное/скриптовое ведение звонка вместо живого диалога — это явный признак пассивной, шаблонной позиции менеджера, не выше 1. Снижает оценку: клиент управляет звонком, менеджер только отвечает на вопросы; менеджер давит жёстко/агрессивно вопреки явным сигналам дискомфорта клиента; клиент явно назвал звонок скриптовым/формальным.

ТАКЖЕ ИЗВЛЕКИ из текста:
- link: ссылка на заявку или ID сделки (если есть в тексте, иначе "")
- product: название курса или продукта
- cluster: кластер / направление (например: ИИ и нейросети, Управление, Маркетинг — если не указано, "")
- manager: ФИО менеджера (или имя, если только имя)
- date: дата звонка в формате ДД.ММ.ГГГГ (если есть в тексте, иначе "")

ДЛЯ КАЖДОГО из 12 критериев напиши отдельный комментарий (criteria_comments) — 1-2 предложения, конкретно почему такая оценка, с опорой на реальные детали звонка (не общие фразы).

comment_full — развёрнутая обратная связь для РОПа: сильные стороны звонка (только если они реально повлияли на продажу) → зоны роста → 1-2 дословные фразы менеджера как пример → рекомендации, что сказать или сделать иначе. Не пересказывай звонок и не добавляй общие похвалы.

comment_short — основные аналитические подсветы по звонку, которые сохраняются в колонку V таблицы. Несмотря на историческое имя поля short, это НЕ краткое резюме из 2-3 предложений. Напиши ёмкий содержательный разбор на русском для РОПа и внутренней аналитики команды:
- НЕ обращайся к менеджеру по имени и не пиши текст как личное сообщение или готовую ОС напрямую сотруднику;
- не используй второе лицо и прямые наставления («тебе нужно», «сделай», «обрати внимание»). Описывай наблюдения нейтрально: «менеджер не раскрыл...», «это ослабило продажу...», «стоило уточнить...», «в следующих звонках важно...»;
- тон деловой, конкретный и требовательный, но аналитический, без унижения, грубости, лести и воды;
- используй 4-7 коротких абзацев и 2-4 уместных эмодзи из набора ⚠️ ❗️ 🚫 📌; не ставь эмодзи механически перед каждым абзацем;
- выбери только 3-5 важнейших точек, реально повлиявших на вероятность сделки; не перечисляй все 12 критериев и не пересказывай транскрипцию;
- для каждой важной точки соблюдай логику: что произошло → как это повлияло на вероятность сделки → какой подход был бы сильнее;
- опирайся на конкретные реплики клиента или менеджера, когда они усиливают вывод, но не выдумывай цитаты;
- отдельно проверь: управление и момент перехода к цене; глубину текущей ситуации, желаемого результата и болей; презентацию через задачи клиента; качество работы с ценой/сравнением/возражениями; конкретность следующего шага;
- упоминай длительность звонка и делай вывод «слишком короткий/длинный» ТОЛЬКО если длительность явно есть в транскрипте, таймкодах или иных входных данных. Никогда не угадывай её;
- если клиент сравнивает программы, рекомендуй честное сопоставление по задачам, практике, формату и результату, а не голословное обесценивание конкурента;
- дедлайн, дефицит или катализатор (честная скидка до 5%, дополнительный курс или бонус) предлагай только после раскрытия ценности и как способ закрепить конкретный следующий шаг, а не как манипуляцию;
- закончи отдельным коротким абзацем: «Логика следующих звонков: текущая ситуация → желаемый результат → боли и сложности → презентация через запрос → работа с сомнениями → конкретный следующий шаг.» При необходимости адаптируй названия этапов к конкретному звонку, сохранив эту последовательность.

Роли в тексте могут быть не размечены или размечены ненадёжно (например Speaker A/B). Определяй кто менеджер, а кто клиент по смыслу речи: менеджер задаёт вопросы, презентует продукт, ведёт к продаже; клиент отвечает, выражает сомнения.

ВЕРНИ ТОЛЬКО JSON, без пояснений, без markdown, без обрамления в ```:
{
  "link": "",
  "product": "",
  "cluster": "",
  "manager": "",
  "date": "",
  "scores": {
    "privetstvie": 0,
    "programmirovanie": 0,
    "vyyavlenie": 0,
    "rezyume": 0,
    "apseil": 0,
    "prezentatsiya": 0,
    "vozrazheniya": 0,
    "forma_oplaty": 0,
    "oplata_moment": 0,
    "sleduyuschiy_shag": 0,
    "rekomendatsiya": 0,
    "aktivnaya_pozitsiya": 0
  },
  "criteria_comments": {
    "privetstvie": "",
    "programmirovanie": "",
    "vyyavlenie": "",
    "rezyume": "",
    "apseil": "",
    "prezentatsiya": "",
    "vozrazheniya": "",
    "forma_oplaty": "",
    "oplata_moment": "",
    "sleduyuschiy_shag": "",
    "rekomendatsiya": "",
    "aktivnaya_pozitsiya": ""
  },
  "comment_full": "",
  "comment_short": ""
}"""

SCORE_FIELDS = [
    "privetstvie", "programmirovanie", "vyyavlenie", "rezyume", "apseil",
    "prezentatsiya", "vozrazheniya", "forma_oplaty", "oplata_moment",
    "sleduyuschiy_shag", "rekomendatsiya", "aktivnaya_pozitsiya",
]


def evaluate_call(transcript: str) -> dict:
    if not ANTHROPIC_API_KEY:
        raise RuntimeError(
            f"Не задан ANTHROPIC_API_KEY. Добавь ключ в файл {BASE_DIR / '.env'}."
        )
    payload = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": 4500,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": f"Проанализируй этот звонок:\n\n{transcript}"}],
    }
    r = _session().post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=240,
    )
    if not r.ok:
        raise RuntimeError(f"Claude API вернул {r.status_code}: {r.text[:500]}")
    data = r.json()
    try:
        content = data["content"][0]["text"].strip()
    except Exception as e:
        raise RuntimeError(f"Неожиданный ответ Claude API: {data}") from e
    return _parse_claude_json(content)


def _parse_claude_json(content: str) -> dict:
    clean = re.sub(r"```(?:json)?", "", content).strip().rstrip("`")
    for candidate in [clean, content]:
        try:
            data = json.loads(candidate)
            if isinstance(data, dict) and "scores" in data:
                return data
        except Exception:
            pass
    m = re.search(r"\{[\s\S]+\}", clean)
    if m:
        data = json.loads(m.group())
        if isinstance(data, dict) and "scores" in data:
            return data
    raise RuntimeError(f"Не удалось разобрать JSON от Claude: {content[:300]}")


# ===================== Google Sheets =====================

def _load_service_account() -> dict:
    if GOOGLE_SERVICE_ACCOUNT_JSON:
        return json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)
    with open(GOOGLE_SERVICE_ACCOUNT_PATH, encoding="utf-8") as f:
        return json.load(f)


def get_access_token() -> str:
    from jose import jwt as jose_jwt

    sa = _load_service_account()
    now = int(time.time())
    claim = {
        "iss": sa["client_email"],
        "scope": "https://www.googleapis.com/auth/spreadsheets",
        "aud": "https://oauth2.googleapis.com/token",
        "exp": now + 3600,
        "iat": now,
    }
    assertion = jose_jwt.encode(claim, sa["private_key"], algorithm="RS256")
    r = _session().post(
        "https://oauth2.googleapis.com/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        },
    )
    r.raise_for_status()
    return r.json()["access_token"]


def list_sheet_titles(access_token: str) -> list[str]:
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}?fields=sheets.properties.title"
    r = _session().get(url, headers={"Authorization": f"Bearer {access_token}"})
    r.raise_for_status()
    sheets = r.json().get("sheets", [])
    return [s["properties"]["title"] for s in sheets if s.get("properties", {}).get("title")]


def find_first_empty_row(access_token: str, sheet_name: str) -> int:
    """Сканирует колонку D снизу вверх начиная со строки 5 — как в transcription_analyzer.gs"""
    range_enc = requests.utils.quote(f"{sheet_name}!D5:D100000")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}/values/{range_enc}"
    r = _session().get(url, headers={"Authorization": f"Bearer {access_token}"})
    r.raise_for_status()
    values = r.json().get("values", [])
    for i in range(len(values) - 1, -1, -1):
        cell = values[i][0] if values[i] else ""
        if str(cell).strip():
            return 5 + i + 1
    return 5


def write_row_to_sheet(access_token: str, sheet_name: str, row_num: int, data: dict) -> None:
    s = data.get("scores", {})
    today = datetime.now().strftime("%d.%m.%Y")

    def n(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0

    def put(a1_range: str, values: list) -> None:
        range_enc = requests.utils.quote(f"{sheet_name}!{a1_range}")
        url = (f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}"
               f"/values/{range_enc}?valueInputOption=USER_ENTERED")
        r = _session().put(
            url,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json={"values": [values]},
        )
        r.raise_for_status()

    n_ = row_num
    put(f"A{n_}:D{n_}", [data.get("link", ""), data.get("product", ""), data.get("cluster", ""), data.get("manager", "")])
    put(f"F{n_}", [data.get("date") or today])
    put(f"G{n_}:K{n_}", [n(s.get("privetstvie")), n(s.get("programmirovanie")), n(s.get("vyyavlenie")), n(s.get("rezyume")), n(s.get("apseil"))])
    put(f"M{n_}:N{n_}", [n(s.get("prezentatsiya")), n(s.get("vozrazheniya"))])
    put(f"P{n_}:R{n_}", [n(s.get("forma_oplaty")), n(s.get("oplata_moment")), n(s.get("sleduyuschiy_shag"))])
    v_comment = data.get("comment_short") or data.get("comment", "")
    put(f"T{n_}:V{n_}", [n(s.get("rekomendatsiya")), n(s.get("aktivnaya_pozitsiya")), v_comment])


# ===================== История =====================

def save_to_history(filename: str, transcript: str, result: dict | None) -> None:
    ts = int(time.time())
    safe_name = "".join(c if c.isalnum() or c in "._- " else "_" for c in filename)
    path = HISTORY_DIR / f"{ts}_{safe_name}.json"
    path.write_text(
        json.dumps(
            {"file": filename, "transcript": transcript, "result": result,
             "_date": datetime.now().strftime("%d.%m.%Y %H:%M")},
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )


# ===================== Роуты =====================

@app.get("/", response_class=HTMLResponse)
async def index(_: None = Depends(require_auth)):
    return INDEX_HTML


@app.get("/sheets")
async def sheets(_: None = Depends(require_auth)):
    try:
        token = get_access_token()
        titles = list_sheet_titles(token)
        return JSONResponse({"sheets": titles, "default": SHEET_NAME})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/transcribe")
async def transcribe(file: UploadFile = File(...), _: None = Depends(require_auth)):
    filename = file.filename
    raw = await file.read()

    try:
        if filename.lower().endswith((".txt", ".md", ".json")):
            text = parse_transcript_file(filename, raw)
        else:
            tmp_path = HISTORY_DIR / f"_tmp_{int(time.time())}_{filename}"
            tmp_path.write_bytes(raw)
            try:
                text = transcribe_with_groq(tmp_path, filename)
            finally:
                tmp_path.unlink(missing_ok=True)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

    if not text.strip():
        return JSONResponse({"error": "Пустая расшифровка"}, status_code=400)

    return JSONResponse({"transcript": text, "filename": filename})


@app.post("/evaluate")
async def evaluate(request: Request, _: None = Depends(require_auth)):
    data = await request.json()
    transcript = data.get("transcript", "")
    filename = data.get("filename", "")
    if not transcript.strip():
        return JSONResponse({"error": "Нет текста транскрипции"}, status_code=400)
    try:
        result = evaluate_call(transcript)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    save_to_history(filename, transcript, result)
    return JSONResponse({"result": result})


@app.post("/save")
async def save(request: Request, _: None = Depends(require_auth)):
    data = await request.json()
    sheet_name = (data.get("sheet") or SHEET_NAME).strip()
    try:
        token = get_access_token()
        row_num = find_first_empty_row(token, sheet_name)
        write_row_to_sheet(token, sheet_name, row_num, data.get("result", {}))
        return JSONResponse({"status": "ok", "row": row_num, "sheet": sheet_name})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
