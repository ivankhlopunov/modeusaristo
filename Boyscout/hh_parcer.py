import argparse
import json
import os
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib import error, parse, request


SOURCE = "hh.ru"
API_URL = "https://api.hh.ru/vacancies"
PROFESSION_QUERIES = {
    "Python Developer": "Python OR питон",
    "Java Developer": "Java",
    "Data Analyst": '"Data Analyst" OR "аналитик данных" OR "SQL аналитик"',
}
TITLE_PATTERNS = {
    "Python Developer": r"python|питон",
    "Java Developer": r"\bjava\b",
    "Data Analyst": r"data analyst|аналитик данных|sql[ -]аналитик",
}


class HHAPIError(RuntimeError):
    pass


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _VacancyText(HTMLParser):
    _BREAKS = {"br", "p", "div", "li", "ul", "ol", "h1", "h2", "h3"}

    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self._BREAKS:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self._BREAKS:
            self.parts.append(" ")

    def handle_data(self, data):
        self.parts.append(data)


def _plain_text(value):
    if not isinstance(value, str):
        return ""
    parser = _VacancyText()
    parser.feed(value)
    parser.close()
    return " ".join("".join(parser.parts).split())


def _object(value):
    return value if isinstance(value, dict) else {}


def _get(opener, headers, url, params=None, *, allow_missing=False):
    if params:
        url = f"{url}?{parse.urlencode(params)}"
    try:
        with opener.open(request.Request(url, headers=headers), timeout=15) as response:
            payload = json.load(response)
    except error.HTTPError as exc:
        with exc:
            status = exc.code
            if status == 404 and allow_missing:
                return None
            if status in {401, 403}:
                raise HHAPIError(f"hh.ru вернул HTTP {status}. Проверьте токен приложения и его доступ.") from None
            if status == 429:
                retry_after = exc.headers.get("Retry-After", "")
                wait = f" Retry-After: {retry_after}." if re.fullmatch(r"[0-9]+", retry_after) else ""
                raise HHAPIError(f"hh.ru ограничил частоту запросов (HTTP 429).{wait} Повторите позже.") from None
            raise HHAPIError(f"hh.ru вернул HTTP {status}") from None
    except OSError as exc:
        raise HHAPIError(f"Ошибка соединения с hh.ru ({type(exc).__name__})") from None
    except ValueError:
        raise HHAPIError("hh.ru вернул ответ, который не удалось прочитать как JSON") from None
    if not isinstance(payload, dict):
        raise HHAPIError("hh.ru вернул JSON неожиданной структуры")
    return payload


def _map_vacancy(item, detail, profession, vacancy_id, collected_at):
    snippet = _object(item.get("snippet"))
    skills = detail.get("key_skills")
    return {
        "id": vacancy_id,
        "source": SOURCE,
        "profession": profession,
        "name": detail.get("name") or item.get("name"),
        "company": _object(detail.get("employer") or item.get("employer")).get("name"),
        "region": _object(detail.get("area") or item.get("area")).get("name"),
        "experience": _object(detail.get("experience") or item.get("experience")).get("name"),
        "requirements": _plain_text(snippet.get("requirement")),
        "responsibilities": _plain_text(snippet.get("responsibility")),
        "description": _plain_text(detail.get("description")),
        "skills": [
            skill["name"]
            for skill in skills
            if isinstance(skill, dict) and isinstance(skill.get("name"), str)
        ] if isinstance(skills, list) else [],
        "url": detail.get("alternate_url") or item.get("alternate_url")
        or f"https://hh.ru/vacancy/{vacancy_id}",
        "published_at": detail.get("published_at") or item.get("published_at"),
        "collected_at": collected_at,
    }


def search_vacancies(profession, limit=20, max_pages=3):
    token = os.environ.get("HH_ACCESS_TOKEN", "").strip()
    if not token:
        raise HHAPIError("Для hh.ru задайте HH_ACCESS_TOKEN с токеном приложения")
    if profession not in PROFESSION_QUERIES or limit < 1 or max_pages < 1:
        raise ValueError("Нужны поддерживаемая профессия и положительные limit и max_pages")

    title_pattern = re.compile(TITLE_PATTERNS[profession], re.IGNORECASE)
    per_page = min(max(limit, 20), 100)
    collected_at = datetime.now(timezone.utc).isoformat()
    vacancies = []
    seen = set()
    headers = {
        "Authorization": f"Bearer {token}",
        "HH-User-Agent": os.environ.get("HH_USER_AGENT", "").strip() or "ModeusAristo/1.0",
        "Accept": "application/json",
    }
    opener = request.build_opener(_NoRedirect())
    for page in range(min(max_pages, 2000 // per_page)):
        payload = _get(opener, headers, API_URL, {
            "text": PROFESSION_QUERIES[profession],
            "search_field": "name",
            "page": page,
            "per_page": per_page,
        })
        items = payload.get("items")
        pages = payload.get("pages")
        if not isinstance(items, list) or type(pages) is not int or pages < 0:
            raise HHAPIError("В выдаче hh.ru отсутствуют корректные items или pages")
        for item in items:
            item = _object(item)
            vacancy_id = str(item.get("id", ""))
            if not re.fullmatch(r"[0-9]+", vacancy_id) or vacancy_id in seen:
                continue
            title = item.get("name")
            if not isinstance(title, str) or not title_pattern.search(title):
                continue
            if profession == "Java Developer" and "javascript" in title.casefold():
                continue
            seen.add(vacancy_id)
            detail = _get(opener, headers, f"{API_URL}/{vacancy_id}", allow_missing=True)
            if detail is None or detail.get("archived"):
                continue
            vacancies.append(_map_vacancy(item, detail, profession, vacancy_id, collected_at))
            if len(vacancies) >= limit:
                return vacancies
        if page + 1 >= pages or not items:
            break
    return vacancies


def main():
    parser = argparse.ArgumentParser(description="Сбор вакансий через API hh.ru")
    parser.add_argument("--profession", choices=PROFESSION_QUERIES, default="Python Developer")
    parser.add_argument("--limit", type=int, default=5, help="Максимальное число вакансий")
    parser.add_argument("--output", type=Path, help="Путь к файлу JSON в UTF-8")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit должен быть больше нуля")

    try:
        vacancies = search_vacancies(args.profession, limit=args.limit)
        document = json.dumps(
            {"source": SOURCE, "total": len(vacancies), "vacancies": vacancies},
            ensure_ascii=False,
            indent=2,
        )
        if args.output:
            args.output.write_text(document + "\n", encoding="utf-8")
            print(f"Сохранено вакансий: {len(vacancies)}. Файл: {args.output}")
        else:
            print(document)
    except (HHAPIError, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
