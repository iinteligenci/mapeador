"""Prospecção automática Vira On e envio de propostas ao grupo privado Leads."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from database.db import get_leads, get_proposals, init_db, save_proposal, get_automation_settings, set_automation_settings
from notifications.whatsapp_self import send_to_group


def _db_path() -> str:
    return os.getenv("DATABASE_PATH", "data/mapeador.sqlite3")


def _connect() -> sqlite3.Connection:
    path = Path(_db_path()).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def _init_log() -> None:
    init_db(_db_path())
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_log (
                event_key TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                sent_date TEXT NOT NULL,
                sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_daily_runs (
                run_date TEXT PRIMARY KEY,
                completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_send_claims (
                event_key TEXT PRIMARY KEY,
                claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS prospecting_batch_send_slots (
                event_key TEXT PRIMARY KEY,
                started_after_lead_id INTEGER NOT NULL,
                claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_schedule_settings (
                id INTEGER PRIMARY KEY CHECK (id=1),
                enabled INTEGER NOT NULL DEFAULT 1,
                times_json TEXT NOT NULL DEFAULT '["09:00"]',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("INSERT OR IGNORE INTO notification_schedule_settings(id, enabled, times_json) VALUES (1, 1, '[\"09:00\"]')")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS prospecting_batches (
                id INTEGER PRIMARY KEY CHECK(id=1),
                active INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL DEFAULT '',
                target_count INTEGER NOT NULL DEFAULT 50,
                started_after_lead_id INTEGER NOT NULL DEFAULT 0,
                watermark_initialized INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Migrate an existing database BEFORE any query or INSERT references
        # the new columns. CREATE TABLE IF NOT EXISTS does not alter old tables.
        batch_columns = {row["name"] for row in conn.execute("PRAGMA table_info(prospecting_batches)").fetchall()}
        if "started_after_lead_id" not in batch_columns:
            conn.execute("ALTER TABLE prospecting_batches ADD COLUMN started_after_lead_id INTEGER NOT NULL DEFAULT 0")
        if "watermark_initialized" not in batch_columns:
            conn.execute("ALTER TABLE prospecting_batches ADD COLUMN watermark_initialized INTEGER NOT NULL DEFAULT 0")
        conn.execute("INSERT OR IGNORE INTO prospecting_batches(id, active, started_at, target_count, started_after_lead_id, watermark_initialized) VALUES (1, 0, '', 50, 0, 0)")
        # Upgrade any batch that was already active before the lead-ID watermark existed.
        conn.execute(
            "UPDATE prospecting_batches SET started_after_lead_id="
            "(SELECT COALESCE(MAX(id), 0) FROM leads), watermark_initialized=1 "
            "WHERE active=1 AND watermark_initialized=0"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notification_schedule_runs (
                run_date TEXT NOT NULL,
                scheduled_time TEXT NOT NULL,
                completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(run_date, scheduled_time)
            )
        """)



def get_prospecting_batch() -> dict:
    _init_log()
    with _connect() as conn:
        row = conn.execute(
            "SELECT active, started_at, target_count, started_after_lead_id FROM prospecting_batches WHERE id=1"
        ).fetchone()
    return {
        "active": bool(row["active"]),
        "started_at": row["started_at"],
        "target_count": int(row["target_count"] or 50),
        "started_after_lead_id": int(row["started_after_lead_id"] or 0),
    } if row else {
        "active": False, "started_at": "", "target_count": 50, "started_after_lead_id": 0
    }


def get_prospecting_batch_progress() -> dict:
    """Retorna progresso do lote atual sem alterar seus dados."""
    batch = get_prospecting_batch()
    batch["sent"] = _batch_sent_count(int(batch.get("started_after_lead_id") or 0))
    return batch


def start_prospecting_batch() -> None:
    """Inicia um lote novo usando o maior ID atual para excluir todo o histórico."""
    _init_log()
    with _connect() as conn:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM leads").fetchone()
        watermark = int(row["max_id"] or 0)
        conn.execute(
            "UPDATE prospecting_batches SET active=1, started_at=CURRENT_TIMESTAMP, "
            "target_count=50, started_after_lead_id=?, watermark_initialized=1 WHERE id=1",
            (watermark,),
        )


def stop_prospecting_batch() -> None:
    _init_log()
    with _connect() as conn:
        conn.execute("UPDATE prospecting_batches SET active=0 WHERE id=1")


def _batch_sent_count(started_after_lead_id: int) -> int:
    """Conta apenas envios únicos de leads criados depois do início deste lote."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM notification_log "
            "WHERE category='proposal_digital' AND event_key LIKE 'proposal:digital:%' "
            "AND CAST(SUBSTR(event_key, LENGTH('proposal:digital:') + 1) AS INTEGER) > ?",
            (int(started_after_lead_id or 0),),
        ).fetchone()
    return int(row["n"] or 0)


def get_notification_schedule() -> dict:
    _init_log()
    with _connect() as conn:
        row = conn.execute("SELECT enabled, times_json FROM notification_schedule_settings WHERE id=1").fetchone()
    try:
        times = json.loads(row["times_json"]) if row else ["09:00"]
    except (TypeError, json.JSONDecodeError):
        times = ["09:00"]
    return {"enabled": bool(row["enabled"]) if row else True, "times": times}


def set_notification_schedule(enabled: bool, times_text: str) -> list[str]:
    """Salva horários HH:MM separados por vírgula."""
    values = []
    for item in str(times_text or "").replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", item):
            raise ValueError(f"Horário inválido: {item}. Use HH:MM, por exemplo 09:00.")
        if item not in values:
            values.append(item)
    if not values:
        raise ValueError("Digite pelo menos um horário, por exemplo 09:00.")
    values.sort()
    _init_log()
    with _connect() as conn:
        conn.execute("UPDATE notification_schedule_settings SET enabled=?, times_json=?, updated_at=CURRENT_TIMESTAMP WHERE id=1",
                     (int(enabled), json.dumps(values)))
    return values


def _schedule_run_done(today: str, scheduled_time: str) -> bool:
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM notification_schedule_runs WHERE run_date=? AND scheduled_time=?",
                            (today, scheduled_time)).fetchone() is not None


def _mark_schedule_run(today: str, scheduled_time: str) -> None:
    with _connect() as conn:
        conn.execute("INSERT OR IGNORE INTO notification_schedule_runs(run_date, scheduled_time) VALUES (?, ?)",
                     (today, scheduled_time))


def run_scheduled_notifications() -> tuple[bool, str]:
    """Executa um envio pendente do lote ativo, sem janela de horário."""
    _init_log()
    today = datetime.now().astimezone().date().isoformat()
    batch = get_prospecting_batch()
    if not batch.get("active"):
        return False, "Não há lote de prospecção ativo."
    count_digital, ok_digital = _send_proposals("digital", today, 1, created_after_id=batch.get("started_after_lead_id", 0))
    return ok_digital, f"{count_digital} novo(s) estabelecimento(s) com WhatsApp enviados ao grupo Leads."


def _was_sent(event_key: str) -> bool:
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM notification_log WHERE event_key=?", (event_key,)).fetchone() is not None


def _mark_sent(event_key: str, category: str, label: str, today: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO notification_log(event_key, category, label, sent_date) VALUES (?, ?, ?, ?)",
            (event_key, category, label, today),
        )


def _claim_send(event_key: str) -> bool:
    """Reserva atomicamente um envio para impedir concorrência entre os dois workers."""
    with _connect() as conn:
        conn.execute(
            "DELETE FROM notification_send_claims WHERE claimed_at < datetime('now', '-10 minutes')"
        )
        cur = conn.execute(
            "INSERT OR IGNORE INTO notification_send_claims(event_key) VALUES (?)",
            (event_key,),
        )
        return cur.rowcount == 1


def _release_send_claim(event_key: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM notification_send_claims WHERE event_key=?", (event_key,))


def _claim_batch_send_slot(event_key: str, watermark: int, target_count: int = 50) -> bool:
    """Reserva uma das vagas do lote atomicamente, somando envios concluídos e reservas ativas."""
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM prospecting_batch_send_slots WHERE claimed_at < datetime('now', '-10 minutes')"
        )
        sent = conn.execute(
            "SELECT COUNT(*) AS n FROM notification_log "
            "WHERE category='proposal_digital' AND event_key LIKE 'proposal:digital:%' "
            "AND CAST(SUBSTR(event_key, LENGTH('proposal:digital:') + 1) AS INTEGER) > ?",
            (int(watermark or 0),),
        ).fetchone()
        reserved = conn.execute(
            "SELECT COUNT(*) AS n FROM prospecting_batch_send_slots WHERE started_after_lead_id=?",
            (int(watermark or 0),),
        ).fetchone()
        if int(sent["n"] or 0) + int(reserved["n"] or 0) >= int(target_count):
            return False
        cur = conn.execute(
            "INSERT OR IGNORE INTO prospecting_batch_send_slots(event_key, started_after_lead_id) VALUES (?, ?)",
            (event_key, int(watermark or 0)),
        )
        return cur.rowcount == 1


def _release_batch_send_slot(event_key: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM prospecting_batch_send_slots WHERE event_key=?", (event_key,))


def _count_sent_today(category: str, today: str) -> int:
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM notification_log WHERE category=? AND sent_date=?",
            (category, today),
        ).fetchone()
        return int(row["n"] or 0)


def _daily_complete(today: str) -> bool:
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM notification_daily_runs WHERE run_date=?", (today,)).fetchone() is not None


def _mark_daily_complete(today: str) -> None:
    with _connect() as conn:
        conn.execute("INSERT OR IGNORE INTO notification_daily_runs(run_date) VALUES (?)", (today,))


def _emails(value: object) -> list[str]:
    raw = str(value or "")
    return list(dict.fromkeys(
        item.strip() for item in re.split(r"[,;\s]+", raw)
        if "@" in item and "." in item.rsplit("@", 1)[-1]
    ))


def _whatsapp(lead: dict) -> str:
    """Retorna WhatsApp salvo no campo próprio, sem confundir telefone comercial."""
    confidence = re.sub(r"\s+", " ", str(lead.get("contact_confidence") or "")).strip().casefold()
    source = str(lead.get("contact_source") or "").strip().casefold()
    verified_sources = {
        "link público de whatsapp na ficha do google maps",
        "whatsapp publicado explicitamente no site",
        "whatsapp explicitamente identificado em página pública",
    }

    # O coletor grava WhatsApp em campos separados de telefone comum. Aceita
    # variações antigas da descrição quando há origem pública registrada.
    confidence_is_explicit = (
        confidence in verified_sources
        or ("whatsapp" in confidence and any(
            marker in confidence for marker in ("public", "públic", "explicit", "site", "pagina", "página", "ficha")
        ))
    )
    source_is_explicit = any(
        marker in source for marker in ("wa.me/", "whatsapp.com/", "api.whatsapp.com", "whatsapp://")
    )
    has_dedicated_whatsapp = bool(
        str(lead.get("contact_whatsapp") or "").strip()
        or str(lead.get("contact_whatsapps") or "").strip()
    )
    if not (confidence_is_explicit or source_is_explicit or (has_dedicated_whatsapp and bool(source))):
        return ""

    raw = str(lead.get("contact_whatsapp") or lead.get("contact_whatsapps") or "").strip()
    raw = re.split(r"[,;\n]+", raw)[0].strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) in (10, 11):
        digits = "55" + digits
    return "+" + digits if 12 <= len(digits) <= 13 else ""


def get_verified_whatsapp(lead: dict) -> str:
    """Interface pública para a automação validar a origem do número."""
    return _whatsapp(lead)


def build_digital_analysis(lead: dict) -> dict:
    """Gera rascunho Vira On local e imediato, sem depender de chamada à IA."""
    name = str(lead.get("name") or "seu estabelecimento").strip()
    category = str(lead.get("category") or "negócio de alimentação").strip()
    score = 60 if lead.get("website") else 55
    return {
        "score": score,
        "justificativa": (
            f"{category} identificado em fonte pública. Triagem inicial para a Vira On; "
            "a presença digital não foi auditada automaticamente e deve ser conferida antes da abordagem."
        ),
        "mensagem": (
            f"Olá! Tudo bem? Aqui é da Vira On. Ajudamos negócios de alimentação como {name} "
            "a fortalecer a presença digital com vídeos e conteúdo para redes sociais. "
            "Posso te enviar uma apresentação rápida?"
        ),
    }


def _fold(value: str) -> str:
    """Normaliza texto para comparar cidades e bairros sem depender de acentos."""
    import unicodedata
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").casefold()).strip()


def _city_from_address(address: str) -> str:
    """Identifica município nos segmentos finais do endereço do Google Maps."""
    cities = {
        "Vitória": ("vitoria",),
        "Vila Velha": ("vila velha",),
        "Cariacica": ("cariacica",),
        "Serra": ("serra",),
        "Viana": ("viana",),
        "Guarapari": ("guarapari",),
        "Fundão": ("fundao",),
        "Domingos Martins": ("domingos martins",),
        "Marechal Floriano": ("marechal floriano",),
        "Santa Leopoldina": ("santa leopoldina",),
        "Aracruz": ("aracruz",),
        "João Neiva": ("joao neiva",),
        "Anchieta": ("anchieta",),
        "Iconha": ("iconha",),
        "Piúma": ("piuma",),
    }
    parts = [part.strip() for part in re.split(r"[,|]", str(address or "")) if part.strip()]
    # O município costuma aparecer no final do endereço; evita confundir nomes de ruas
    # ou estabelecimentos com o município.
    tail = _fold(" ".join(parts[-3:]))
    for canonical, variants in cities.items():
        if any(re.search(r"\b" + re.escape(variant) + r"\b", tail) for variant in variants):
            return canonical
    return ""


def _neighborhood(lead: dict) -> str:
    """Retorna bairro + município, evitando juntar bairros homônimos de cidades diferentes."""
    address = re.sub(r"\s+", " ", str(lead.get("address") or lead.get("formatted_address") or "")).strip()
    folded = _fold(address)
    city = _city_from_address(address) or _city_from_address(
        str(lead.get("city") or lead.get("municipality") or lead.get("locality") or "")
    )

    aliases = [
        ("Praia da Costa", ("praia da costa",)),
        ("Coqueiral de Itaparica", ("coqueiral de itaparica",)),
        ("Praia de Itaparica", ("praia de itaparica",)),
        ("Praia das Gaivotas", ("praia das gaivotas", "gaivotas")),
        ("Nossa Senhora da Penha", ("nossa sra. da penha", "nossa sra da penha", "nossa senhora da penha")),
        ("Divino Espirito Santo", ("divino espirito santo",)),
        ("Centro", ("centro de vila velha",)),
        ("Morada de Laranjeiras", ("morada de laranjeiras",)),
        ("Jardim da Penha", ("jardim da penha",)),
        ("Jardim Camburi", ("jardim camburi",)),
        ("Praia do Canto", ("praia do canto",)),
        ("Mata da Praia", ("mata da praia",)),
        ("Bento Ferreira", ("bento ferreira",)),
        ("Enseada do Sua", ("enseada do sua",)),
        ("Campo Grande", ("campo grande",)),
        ("Jardim América", ("jardim america",)),
        ("Marcílio de Noronha", ("marcilio de noronha",)),
        ("Praia do Morro", ("praia do morro",)),
        ("Praia Grande", ("praia grande",)),
        ("Itapuã", ("itapua",)),
        ("Ataíde", ("ataide",)),
        ("Glória", ("gloria",)),
        ("Soteco", ("soteco",)),
        ("Goiabeiras", ("goiabeiras",)),
        ("Maruípe", ("maruipe",)),
        ("Itararé", ("itarare",)),
        ("Jacaraípe", ("jacaraipe",)),
        ("Laranjeiras", ("laranjeiras",)),
        ("Feu Rosa", ("feu rosa",)),
        ("Barcelona", ("barcelona",)),
        ("Carapina", ("carapina",)),
        ("Itacibá", ("itaciba",)),
        ("Alto Lage", ("alto lage",)),
        ("Muquicaba", ("muquicaba",)),
        ("Meaípe", ("meaipe",)),
        ("Marcilio de Noronha", ("marcilio de noronha",)),
        ("Centro", ("centro",)),
        ("Feu Rosa", ("feu rosa",)),
        ("Barcelona", ("barcelona",)),
        ("Carapina", ("carapina",)),
        ("Campo Grande", ("campo grande",)),
        ("Itaciba", ("itaciba",)),
        ("Jardim America", ("jardim america",)),
        ("Alto Lage", ("alto lage",)),
        ("Praia do Morro", ("praia do morro",)),
        ("Muquicaba", ("muquicaba",)),
        ("Meaipe", ("meaipe",)),
        ("Marcilio de Noronha", ("marcilio de noronha",)),
        ("Praia Grande", ("praia grande",)),
    ]
    neighborhood = ""
    for canonical, needles in aliases:
        if any(re.search(r"\b" + re.escape(_fold(needle)) + r"\b", folded) for needle in needles):
            neighborhood = canonical
            break

    parts = [part.strip() for part in address.split(",") if part.strip()]
    if not neighborhood:
        # Endereços do Maps variam: "Rua X - Bairro, Cidade - ES" ou
        # "Rua X, Bairro, Cidade, CEP, Brasil". Prioriza o segmento anterior à cidade.
        city_index = next((i for i, part in enumerate(parts) if city and re.search(r"\b" + re.escape(_fold(city)) + r"\b", _fold(part))), -1)
        candidates = []
        if city_index > 0:
            candidates.append(parts[city_index - 1])
            if city_index > 1:
                candidates.append(parts[city_index - 2])
        elif len(parts) >= 3:
            candidates.append(parts[-3])
        for candidate in candidates:
            candidate = re.sub(r"^(?:rua|r\.|avenida|av\.|rodovia|rod\.|estrada|travessa|tv\.)\s+", "", candidate, flags=re.I).strip()
            candidate = re.split(r"\s+[-–]\s+", candidate)[-1].strip()
            candidate = re.sub(r"^(?:(?:loja|lj|quiosque|box|sala)\s*)?\d+\s*[-–:]\s*", "", candidate, flags=re.I).strip()
            candidate_folded = _fold(candidate)
            if candidate and candidate_folded not in {
                "brasil", "brazil", "espirito santo", "es", "vila velha", "vitoria",
                "cariacica", "serra", "viana", "guarapari", "fundao", "domingos martins",
            } and not re.search(r"\b\d{5}-?\d{3}\b", candidate):
                neighborhood = candidate
                break

    if not neighborhood:
        return "Bairro não identificado" + (f" — {city}" if city else "")
    return f"{neighborhood} — {city}" if city else neighborhood


def _is_distributor(lead: dict) -> bool:
    """Exclui atacadistas e distribuidores do público-alvo da Vira On."""
    import unicodedata
    text = unicodedata.normalize(
        "NFKD", f"{lead.get('name', '')} {lead.get('category', '')}"
    ).encode("ascii", "ignore").decode("ascii").casefold()
    text = re.sub(r"\s+", " ", text).strip()
    markers = (
        "distribuidora", "distribuidor", "distribuicao", "atacadista", "atacado",
        "food service", "foodservice", "fornecedor para restaurantes",
        "fornecedor de restaurantes", "distribuicao de alimentos"
    )
    return any(marker in text for marker in markers)


def _eligible_lead(lead: dict) -> bool:
    """WhatsApp público é obrigatório; e-mail é opcional."""
    return bool(_whatsapp(lead))


def _ensure_proposals(limit: int = 50, min_lead_id: int = 0) -> None:
    """Gera exclusivamente propostas Vira On para novos leads com WhatsApp público confirmado."""
    leads = get_leads(path=_db_path())
    proposals = get_proposals(profile="digital", path=_db_path())
    existing = {int(p.get("lead_id") or 0) for p in proposals}
    processed = 0
    for lead in leads:
        lead_id = int(lead.get("id") or 0)
        if lead_id <= int(min_lead_id or 0):
            continue
        if processed >= limit:
            break
        if lead.get("status") in {"removed", "in_person"} or _is_distributor(lead):
            continue
        whatsapp = _whatsapp(lead)
        if not whatsapp or lead_id in existing:
            continue
        analysis_lead = {
            **lead,
            "contact_whatsapp": whatsapp,
            "contact_emails": _emails(lead.get("contact_emails")),
        }
        try:
            analysis = build_digital_analysis(analysis_lead)
            save_proposal(
                lead_id, "digital", "WhatsApp", whatsapp,
                str(lead.get("contact_source") or lead.get("link") or ""),
                analysis, _db_path()
            )
            existing.add(lead_id)
            processed += 1
            print(
                f"Mapeador — proposta Vira On preparada: {lead.get('name') or lead_id}; "
                f"WhatsApp público confirmado.",
                flush=True,
            )
        except Exception as exc:
            logging.warning("Não foi possível preparar proposta Vira On para %s: %s", lead.get("name"), exc)


def _send_proposals(
    profile: str,
    today: str,
    daily_limit: int = 5,
    created_after_id: int | None = None,
    only_lead_id: int | None = None,
) -> tuple[int, bool]:
    """Envia propostas Vira On ao grupo Leads; nunca aborda diretamente a empresa."""
    if profile != "digital":
        return 0, True
    proposals = get_proposals(profile="digital", path=_db_path())
    unique: dict[int, dict] = {}
    for proposal in proposals:
        lead_id = int(proposal.get("lead_id") or 0)
        if not lead_id or lead_id in unique or _is_distributor(proposal):
            continue
        if only_lead_id is not None and lead_id != int(only_lead_id):
            continue
        if created_after_id is not None and lead_id <= int(created_after_id):
            continue
        if _whatsapp(proposal):
            unique[lead_id] = proposal
    unsent = [
        (lead_id, proposal)
        for lead_id, proposal in sorted(unique.items(), key=lambda item: (-int(item[1].get("score") or 0), item[0]))
        if not _was_sent(f"proposal:digital:{lead_id}")
    ]
    if not unsent or daily_limit <= 0:
        return 0, True

    sent_this_cycle = 0
    all_ok = True
    for lead_id, proposal in unsent[:daily_limit]:
        event_key = f"proposal:digital:{lead_id}"
        if _was_sent(event_key) or not _claim_send(event_key):
            continue
        batch_slot_claimed = False
        if created_after_id is not None:
            batch_slot_claimed = _claim_batch_send_slot(event_key, int(created_after_id), 50)
            if not batch_slot_claimed:
                _release_send_claim(event_key)
                continue
        whatsapp = _whatsapp(proposal)
        maps_url = str(proposal.get("maps_url") or "")
        if not maps_url:
            address = str(proposal.get("address") or "")
            maps_url = "https://www.google.com/maps/search/?api=1&query=" + quote(
                str(proposal.get("lead_name") or "") + " " + address
            )
        message = "\n".join([
            "📨 PROPOSTA — VIRA ON",
            f"Empresa: {proposal.get('lead_name') or 'Nome não identificado'}",
            f"Categoria: {proposal.get('category') or 'Não identificada'}",
            f"WhatsApp público confirmado: {whatsapp}",
            f"Endereço: {proposal.get('address') or 'Não identificado'}",
            f"Google Maps: {maps_url}",
            f"Prioridade preliminar: {proposal.get('score', 0)}/100",
            f"Justificativa: {proposal.get('justification') or 'Não informada'}",
            "",
            "MENSAGEM SUGERIDA PELA VIRA ON (rascunho; não enviada à empresa):",
            str(proposal.get("message") or ""),
            "",
            "Proposta enviada somente ao grupo interno Leads para revisão.",
        ])
        try:
            ok, detail = send_to_group(message[:3500], "Leads")
            if ok:
                _mark_sent(event_key, "proposal_digital", str(proposal.get("lead_name") or lead_id), today)
                sent_this_cycle += 1
            else:
                all_ok = False
                logging.warning("Proposta Vira On para %s não enviada: %s", proposal.get("lead_name"), detail)
        finally:
            if batch_slot_claimed:
                _release_batch_send_slot(event_key)
            _release_send_claim(event_key)
    return sent_this_cycle, all_ok


def send_proposal_for_new_lead(lead_id: int) -> tuple[int, bool, str]:
    """Envia imediatamente ao grupo Leads a proposta do lead recém-enriquecido."""
    batch = get_prospecting_batch()
    settings = get_automation_settings(_db_path())
    whatsapp_enabled = os.getenv("WHATSAPP_NOTIFICATIONS", "false").strip().lower() in {"1", "true", "yes", "sim"}
    if not (batch.get("active") and settings.get("enabled") and whatsapp_enabled):
        return 0, True, "Automação pausada; proposta mantida na fila."
    if int(lead_id) <= int(batch.get("started_after_lead_id") or 0):
        return 0, True, "Lead anterior ao lote atual; ignorado."
    sent, ok = _send_proposals(
        "digital", datetime.now().astimezone().date().isoformat(), 1,
        created_after_id=int(batch.get("started_after_lead_id") or 0),
        only_lead_id=int(lead_id),
    )
    if sent:
        total = _batch_sent_count(int(batch.get("started_after_lead_id") or 0))
        print(f"Mapeador — envio imediato Vira On: lead {lead_id}; lote {total}/{batch.get('target_count', 50)}.", flush=True)
    elif not ok:
        logging.warning("Falha no envio imediato da proposta do lead %s.", lead_id)
    return sent, ok, "Enviada ao grupo Leads." if sent else "Ainda sem envio confirmado."


def run_daily_notifications() -> tuple[bool, str]:
    """Executa um ciclo de propostas Vira On."""
    _init_log()
    today = datetime.now().astimezone().date().isoformat()
    _ensure_proposals(limit=50)
    sent, ok = _send_proposals("digital", today, 1)
    return ok, f"Rotina Vira On: {sent} proposta(s) enviada(s) ao grupo Leads."


def run_proposals_now() -> tuple[bool, str]:
    """Executa um ciclo imediato e informa por que propostas não foram enviadas."""
    _init_log()
    today = datetime.now().astimezone().date().isoformat()
    print("Mapeador — diagnóstico manual: lendo estabelecimentos e contatos...", flush=True)
    leads = [
        lead for lead in get_leads(path=_db_path())
        if lead.get("status") not in {"removed", "in_person"} and not _is_distributor(lead)
    ]
    leads_with_email = sum(bool(_emails(lead.get("contact_emails"))) for lead in leads)
    leads_with_whatsapp = sum(bool(_whatsapp(lead)) for lead in leads)
    leads_with_whatsapp_eligible = sum(_eligible_lead(lead) for lead in leads)
    print(
        f"Mapeador — diagnóstico inicial: {len(leads)} estabelecimentos; "
        f"{leads_with_email} com e-mail (opcional), {leads_with_whatsapp} com WhatsApp, "
        f"{leads_with_whatsapp_eligible} elegíveis pelo WhatsApp. Preparando propostas pendentes...",
        flush=True,
    )

    batch = get_prospecting_batch()
    min_lead_id = int(batch.get("started_after_lead_id") or 0) if batch.get("active") else 0
    _ensure_proposals(limit=50, min_lead_id=min_lead_id)
    print("Mapeador — preparação de propostas Vira On concluída; verificando envios...", flush=True)
    proposals = get_proposals(profile="digital", path=_db_path())
    eligible = {}
    for proposal in proposals:
        lead_id = int(proposal.get("lead_id") or 0)
        if lead_id and lead_id not in eligible and not _is_distributor(proposal) and _whatsapp(proposal):
            eligible[lead_id] = proposal
    unsent = [lead_id for lead_id in eligible if not _was_sent(f"proposal:digital:{lead_id}")]
    sent, ok = _send_proposals("digital", today, 1, created_after_id=min_lead_id if batch.get("active") else None)
    detail = (
        f"Banco analisado: {len(leads)} estabelecimentos válidos; "
        f"{leads_with_whatsapp_eligible} com número de WhatsApp público. "
        f"Vira On: {len(eligible)} elegíveis, {len(unsent)} pendentes, {sent} enviados ao grupo Leads."
    )
    return ok, detail

def daily_notifications_loop() -> None:
    """Envia um lead novo por ciclo até completar 50 propostas Vira On."""
    _init_log()
    while True:
        try:
            batch = get_prospecting_batch()
            settings = get_automation_settings(_db_path())
            whatsapp_enabled = os.getenv("WHATSAPP_NOTIFICATIONS", "false").strip().lower() in {"1", "true", "yes", "sim"}
            if batch["active"] and settings.get("enabled") and whatsapp_enabled:
                watermark = int(batch.get("started_after_lead_id") or 0)
                sent_total = _batch_sent_count(watermark)
                if sent_total < batch["target_count"]:
                    _ensure_proposals(limit=50, min_lead_id=watermark)
                    today = datetime.now().astimezone().date().isoformat()
                    sent_cycle, send_ok = _send_proposals(
                        "digital", today, 1, created_after_id=watermark
                    )
                    sent_total = _batch_sent_count(watermark)
                    if sent_cycle or not send_ok:
                        logging.info(
                            "Mapeador — lote Vira On: +%s envio(s); total %s/%s.",
                            sent_cycle, sent_total, batch["target_count"]
                        )
                if sent_total >= batch["target_count"]:
                    stop_prospecting_batch()
                    set_automation_settings(
                        False,
                        settings.get("search_term") or "restaurantes em Vila Velha ES",
                        int(settings.get("batch_size") or 10),
                        _db_path(),
                    )
                    os.environ["WHATSAPP_NOTIFICATIONS"] = "false"
                    env_path = Path(__file__).resolve().parents[1] / ".env"
                    if env_path.exists():
                        try:
                            env_lines = env_path.read_text(encoding="utf-8").splitlines()
                            env_key_found = False
                            for env_index, env_line in enumerate(env_lines):
                                if env_line.strip().startswith("WHATSAPP_NOTIFICATIONS="):
                                    env_lines[env_index] = "WHATSAPP_NOTIFICATIONS=false"
                                    env_key_found = True
                                    break
                            if not env_key_found:
                                env_lines.append("WHATSAPP_NOTIFICATIONS=false")
                            env_path.write_text("\n".join(env_lines).rstrip() + "\n", encoding="utf-8")
                        except OSError as env_exc:
                            logging.warning("Não foi possível persistir WHATSAPP_NOTIFICATIONS=false: %s", env_exc)
                    with _connect() as conn:
                        conn.execute(
                            "UPDATE notification_schedule_settings SET enabled=0, updated_at=CURRENT_TIMESTAMP WHERE id=1"
                        )
                    logging.info(
                        "Mapeador — lote Vira On concluído: %s/%s. Prospecção e WhatsApp desligados.",
                        sent_total, batch["target_count"]
                    )
        except Exception as exc:
            logging.warning("Erro na rotina contínua do lote Vira On: %s", exc)
        time.sleep(5)
