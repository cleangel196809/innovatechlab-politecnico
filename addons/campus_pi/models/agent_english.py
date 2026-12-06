# -*- coding: utf-8 -*-
"""Agente de cursos de inglés.

Solo se activa cuando el curso se llama «inglés»/«english». Estructura: 10 semanas, 4 sesiones de 2 horas por
semana (cuestionario inicial, presentación, lectura, video y cuestionario final) y un taller conversacional
semanal de 2 horas con el docente (80 h + 20 h = 100 h). El botón «Tutor móvil» de WhatsApp aparece al inicio
del curso (ver course_header en templates_layout.xml).
"""
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
from datetime import datetime, time, timedelta

from odoo import fields, models
from odoo.tools import html_escape

from ..tools import deck as deck_tools
from ..tools import kit as kit_tools
from ..tools import syllabus as syl_tools

_logger = logging.getLogger(__name__)

WA_NUMBER = "573208649558"
WA_TEXT = "+57 320 8649558"
WA_URL = "https://wa.me/" + WA_NUMBER
ENGLISH_RE = re.compile(r"(?i)ingl[eé]s|english")
WEEKS = 10
SESSIONS = 4

EN_SYSTEM = (
    "Eres diseñador instruccional y docente de inglés para adultos hispanohablantes del Politécnico Internacional "
    "(Colombia). Creas material claro, amable y progresivo según el nivel del MCER del syllabus. Reglas: "
    "(1) la NARRACIÓN va solo en inglés sencillo del nivel (frases cortas, ritmo lento, sin símbolos ni URL) porque "
    "la lee una voz en inglés; (2) lo que se ve en pantalla va en inglés con apoyo breve en español entre paréntesis "
    "cuando ayude; (3) las explicaciones de la lectura y las retroalimentaciones van en español claro, con el inglés "
    "de los ejemplos; (4) ortografía impecable: tildes, ñ, ¿? e ¡! en español y ortografía correcta en inglés; "
    "(5) no uses Markdown; (6) responde SOLO con JSON válido, sin texto adicional."
)

PLAN_SCHEMA = """{
 "semanas": [{"numero": int, "tema": str, "objetivo": str, "gramatica": [str], "vocabulario": [str],
   "sesiones": [{"titulo": str, "objetivo": str, "enfoque": str}] (exactamente 4),
   "taller": {"titulo": str, "objetivo": str, "agenda": [str] (5-7 pasos con minutos; suman 120),
              "dialogos": [str] (2-3 situaciones de conversación), "evaluacion": str}}] (exactamente 10)
}"""

SCENE_SCHEMA = (
    '{"layout": "portada|puntos|tabla|proceso|comparacion|cierre", "title": str (máx. 60 caracteres), '
    '"subtitle": str, "points": [str] (2-5 líneas de máx. 70 caracteres: lo que se ve), '
    '"table": {"headers": [str], "rows": [[str]]} (solo si layout=tabla), "icon": str (uno de ICONOS), '
    '"icon_label": str (2-4 palabras), "narration": str (lo que dice la voz, en inglés)}'
)
QUESTION_SCHEMA = (
    '{"question": str, "domain": str, "explanation": str, "options": [{"text": str, "correct": bool, '
    '"feedback": str (en español: por qué es correcta o incorrecta)}] (4 opciones, exactamente 1 correcta)}'
)
SESSION_SCHEMA = (
    '{"titulo": str, "presentacion": [ESCENA] (6-8 diapositivas, narración de 40-70 palabras), '
    '"lectura": str (HTML), "video": [ESCENA] (6-8 escenas, narración de 60-90 palabras), '
    '"busqueda_youtube": str, "quiz_inicial": [PREGUNTA] (5), "quiz_final": [PREGUNTA] (5)}\n'
    'ESCENA = ' + SCENE_SCHEMA + '\nPREGUNTA = ' + QUESTION_SCHEMA
)


class CampusCourseEnglish(models.Model):
    _inherit = "campus.course"

    def is_english(self):
        self.ensure_one()
        return bool(ENGLISH_RE.search(self.name or ""))

    def week_groups(self):
        """Agrupa las secciones «Semana N · …» por semana para el índice lateral. Lista vacía si el curso no
        usa semanas (el índice entonces se muestra como siempre)."""
        self.ensure_one()
        groups, cur = [], None
        for sec in self.section_ids:
            m = re.match(r"\s*Semana\s+(\d+)", sec.name or "")
            if m:
                n = int(m.group(1))
                if cur and cur["n"] == n:
                    cur["sections"] = cur["sections"] | sec
                else:
                    cur = {"n": n, "label": "Semana %d" % n, "sections": sec}
                    groups.append(cur)
            else:
                cur = None
                groups.append({"n": 0, "label": sec.name, "sections": sec})
        return groups if any(g["n"] for g in groups) else []


class CampusAgentJobEnglish(models.Model):
    _inherit = "campus.agent.job"

    def _is_english(self, syl, p):
        names = [p.get("name"), syl.get("asignatura"), self.name, self.syllabus_filename,
                 self.regenerate_course_id.name if self.regenerate_course_id else ""]
        return any(ENGLISH_RE.search(n or "") for n in names)

    # ------------------------------------------------------------ plan
    def _en_fallback_plan(self, syl):
        nuc = syl.get("nucleos") or []
        weeks = []
        for w in range(1, WEEKS + 1):
            n = nuc[min((w - 1) * len(nuc) // WEEKS, len(nuc) - 1)] if nuc else {}
            temas = n.get("temas") or []
            weeks.append({
                "numero": w, "tema": "%s – semana %d" % (n.get("titulo") or "Inglés", w),
                "objetivo": n.get("objetivo") or "", "gramatica": [], "vocabulario": [],
                "sesiones": [{"titulo": (temas[((w - 1) * SESSIONS + s) % len(temas)] if temas
                                         else "Sesión %d" % (s + 1)), "objetivo": "", "enfoque": ""}
                             for s in range(SESSIONS)],
                "taller": {"titulo": "Conversation workshop – week %d" % w,
                           "objetivo": "Practicar oralmente con el docente lo trabajado en la semana.",
                           "agenda": ["Calentamiento y repaso (15 min)", "Vocabulario en contexto (20 min)",
                                      "Práctica en parejas (35 min)", "Juego de roles (30 min)",
                                      "Retroalimentación y cierre (20 min)"],
                           "dialogos": [], "evaluacion": ""}})
        return weeks

    def _en_clean_plan(self, raw, syl):
        base = self._en_fallback_plan(syl)
        weeks = raw.get("semanas") if isinstance(raw, dict) else None
        if not isinstance(weeks, list):
            return base
        out = []
        for w in range(WEEKS):
            src = weeks[w] if w < len(weeks) and isinstance(weeks[w], dict) else {}
            dst = dict(base[w])
            for k in ("tema", "objetivo"):
                if src.get(k):
                    dst[k] = str(src[k])
            for k in ("gramatica", "vocabulario"):
                dst[k] = [str(x) for x in src.get(k) or [] if x][:12]
            ses = [s for s in src.get("sesiones") or [] if isinstance(s, dict) and s.get("titulo")]
            for s in range(SESSIONS):
                if s < len(ses):
                    dst["sesiones"][s] = {k: str(ses[s].get(k) or "") for k in ("titulo", "objetivo", "enfoque")}
            tal = src.get("taller") if isinstance(src.get("taller"), dict) else {}
            if tal.get("titulo"):
                dst["taller"] = {"titulo": str(tal.get("titulo")), "objetivo": str(tal.get("objetivo") or ""),
                                 "agenda": [str(x) for x in tal.get("agenda") or [] if x][:8] or dst["taller"]["agenda"],
                                 "dialogos": [str(x) for x in tal.get("dialogos") or [] if x][:4],
                                 "evaluacion": str(tal.get("evaluacion") or "")}
            out.append(dst)
        return out

    def _en_plan_prompt(self, syl):
        return ("SYLLABUS (resumen):\n%s\n\nTEXTO DEL SYLLABUS:\n%s\n\n"
                "Diseña el plan de un curso de inglés de 10 semanas. Cada semana tiene 4 sesiones de clase de 2 horas "
                "(lunes a jueves) y un taller conversacional de 2 horas con el docente (viernes, sábado o domingo): "
                "100 horas en total. Cubre todos los temas, funciones comunicativas, vocabulario y gramática del syllabus "
                "en orden progresivo y respeta su cronograma y sus evaluaciones (por ejemplo, repaso y test en las semanas "
                "que el syllabus indique y evaluación final en la semana 10). Cada sesión debe tener un tema distinto y "
                "concreto, no repetido.\nEsquema JSON exacto:\n%s") % (
            syl_tools.summary(syl)[:7000], (syl.get("texto") or "")[:12000], PLAN_SCHEMA)

    def _en_session_prompt(self, syl, wk, s_idx, level):
        from ..tools.visual import ICON_NAMES
        ses = wk["sesiones"][s_idx - 1]
        ctx = {"semana": wk["numero"], "tema_semana": wk["tema"], "gramatica": wk.get("gramatica"),
               "vocabulario": wk.get("vocabulario"), "sesiones_de_la_semana": [x["titulo"] for x in wk["sesiones"]]}
        return ("CURSO: %s · nivel %s. Semana %d, sesión %d de 4 (2 horas).\nCONTEXTO: %s\nSESIÓN: %s\n\n"
                "Crea el material de la sesión: (a) cuestionario inicial de 5 preguntas de diagnóstico sobre lo que el "
                "estudiante debería saber antes de empezar; (b) presentación de 6-8 diapositivas; (c) lectura en HTML "
                "(solo h4, p, ul, li, b, i y table con class='table'; 450-650 palabras) con calentamiento, vocabulario en "
                "tabla (English | Español), foco gramatical con ejemplos, mini-práctica y consejos en español; (d) video "
                "explicativo de 6-8 escenas; (e) cuestionario final de 5 preguntas distintas a las del inicial sobre lo "
                "aprendido. No repitas contenido de otras sesiones de la semana. El cuestionario usa el dominio "
                "«Vocabulary», «Grammar», «Listening» o «Reading». Marca el nivel %s.\nICONOS disponibles: %s\n"
                "Esquema JSON exacto:\n%s") % (
            syl.get("asignatura") or "Inglés", level, wk["numero"], s_idx, json.dumps(ctx, ensure_ascii=False),
            json.dumps(ses, ensure_ascii=False), level, ", ".join(ICON_NAMES), SESSION_SCHEMA)

    # ------------------------------------------------------ construcción
    def _en_wait(self, futures, total=None, base=31, span=50, label=""):
        pending, last = set(futures), -1
        while pending:
            _done, pending = _futures_wait(pending, timeout=20)
            self._keepalive()
            n = len(futures) - len(pending)
            if total and n != last:
                last = n
                self._say("%s %d/%d" % (label, n, total), base + span * n / float(total))

    def _en_workshop_html(self, wk):
        e = html_escape
        t = wk["taller"]
        out = ["<p><b>Objetivo:</b> %s</p>" % e(t.get("objetivo") or wk.get("objetivo") or "")]
        out.append("<p>Duración: 2 horas · Modalidad: conversación con el docente (viernes, sábado o domingo).</p>")
        out.append("<h4>Agenda</h4><ol>%s</ol>" % "".join("<li>%s</li>" % e(x) for x in t["agenda"]))
        if t.get("dialogos"):
            out.append("<h4>Situaciones de conversación</h4><ul>%s</ul>" % "".join(
                "<li>%s</li>" % e(x) for x in t["dialogos"]))
        if wk.get("vocabulario"):
            out.append("<h4>Vocabulario de la semana</h4><p>%s</p>" % e(", ".join(wk["vocabulario"])))
        if t.get("evaluacion"):
            out.append("<h4>Seguimiento</h4><p>%s</p>" % e(t["evaluacion"]))
        out.append("<p>Para practicar entre sesiones usa el botón <b>Tutor móvil</b> (WhatsApp %s) al inicio del curso.</p>" % WA_TEXT)
        return "".join(out)

    def _en_session_lessons(self, sec, wk, s_idx, data, ses_title):
        Lesson = self.env["campus.lesson"].sudo()
        agent = self.env["campus.ai.agent"].sudo()
        seq = [0]
        pre = "Sesión %d" % s_idx

        def add(ltype, name, summary, content=None, **kw):
            seq[0] += 1
            vals = {"section_id": sec.id, "sequence": seq[0], "name": name[:200], "lesson_type": ltype,
                    "summary": (summary or "")[:250], "content": content or "<p>%s</p>" % html_escape(summary or "")}
            vals.update(kw)
            return Lesson.create(vals)

        for key, dom in (("quiz_inicial", "Cuestionario inicial"), ("quiz_final", "Cuestionario final")):
            qs = []
            for q in data.get(key) or []:
                if isinstance(q, dict):
                    q = dict(q)
                    q["domain"] = dom
                    qs.append(q)
            if qs:
                agent._create_questions(sec.course_id, qs, section=sec)
        slides = deck_tools.normalize(data.get("presentacion"))
        escenas = deck_tools.normalize(data.get("video"))
        lec = data.get("lectura")
        if isinstance(lec, dict):
            lec = lec.get("html")
        if not isinstance(lec, str) or len(lec) < 80:
            lec = "<h4>%s</h4><p>%s</p>" % (html_escape(ses_title), html_escape(
                wk["sesiones"][s_idx - 1].get("objetivo") or wk["objetivo"] or ""))
        add("quiz", "%s · Cuestionario inicial" % pre, "Diagnóstico de 5 preguntas sobre lo que ya sabes del tema.",
            "<p>Responde sin consultar: te ayuda a ver tu punto de partida.</p>", duration_min=10)
        add("presentacion", "%s · Presentación: %s" % (pre, ses_title),
            "Recorrido visual por los conceptos clave, con narración en inglés.", slides_json=slides or False,
            duration_min=25)
        add("lectura", "%s · Lectura: %s" % (pre, ses_title), "Lectura guiada con vocabulario, gramática y práctica.",
            lec, duration_min=30)
        add("video", "%s · Video: %s" % (pre, ses_title), "Explicación narrada por escenas.",
            kit_tools.guion_html(escenas) if escenas else False,
            video_query=("%s %s" % (data.get("busqueda_youtube") or ses_title, "English lesson"))[:200],
            slides_json=escenas or False, duration_min=40)
        add("quiz", "%s · Cuestionario final" % pre, "Cierra la sesión con 5 preguntas sobre lo aprendido.",
            "<p>Responde y revisa la retroalimentación de cada opción.</p>", duration_min=15)

    def _en_frame(self, course, intro, close, syl, plan):
        Lesson = self.env["campus.lesson"].sudo()
        e = html_escape
        Lesson.create({"section_id": intro.id, "sequence": 0, "lesson_type": "lectura", "duration_min": 5,
                       "name": "Tutor móvil · WhatsApp",
                       "summary": "Escríbele a tu tutor móvil por WhatsApp: %s." % WA_TEXT,
                       "content": ("<p>Tu <b>Tutor móvil</b> te acompaña por WhatsApp para resolver dudas y practicar "
                                   "entre sesiones.</p><p><a href='%s' target='_blank' rel='noopener'><b>💬 Abrir chat "
                                   "con el Tutor móvil (%s)</b></a></p>") % (WA_URL, WA_TEXT)})
        rows = "".join("<tr><td>Semana %d</td><td>%s</td><td>%s</td></tr>" % (
            w["numero"], e(w["tema"]), e(" · ".join(s["titulo"] for s in w["sesiones"]))) for w in plan)
        Lesson.create({"section_id": intro.id, "sequence": 1, "lesson_type": "lectura", "duration_min": 20,
                       "name": "Guía del estudiante", "summary": "Cómo funciona el curso: 10 semanas, 4 sesiones y un taller semanal.",
                       "content": ("<h4>Bienvenida</h4><p>%s</p><h4>Cómo se organiza</h4><ul><li>10 semanas · 100 horas.</li>"
                                   "<li>Cada semana: 4 sesiones de 2 horas (lunes a jueves) con cuestionario inicial, "
                                   "presentación, lectura, video y cuestionario final.</li><li>Cada semana: 1 taller "
                                   "conversacional de 2 horas con el docente (viernes, sábado o domingo).</li>"
                                   "<li>Tutor móvil por WhatsApp: %s.</li></ul><h4>Ruta semanal</h4>"
                                   "<table class='table'><tr><th>Semana</th><th>Tema</th><th>Sesiones</th></tr>%s</table>") % (
                           e((syl.get("descripcion") or "").split("\n\n")[0] or course.name), WA_TEXT, rows)})
        Lesson.create({"section_id": close.id, "sequence": 1, "lesson_type": "actividad", "duration_min": 20,
                       "name": "Autoevaluación", "summary": "Reflexión guiada sobre tu proceso y logros.", "content": False})
        Lesson.create({"section_id": close.id, "sequence": 2, "lesson_type": "sesion_virtual", "duration_min": 60,
                       "name": "Cierre y plan de continuidad", "summary": "Sesión de cierre con el docente.",
                       "session_datetime": datetime.combine(close.date_end or fields.Date.today(), time(0, 0)),
                       "ai_guide": "<ul><li>Resultados del curso por semana.</li><li>Plan de práctica para continuar.</li></ul>"})

    def _run_english(self, syl, cert, research, p, target):
        agent = self.env["campus.ai.agent"].sudo()
        Section = self.env["campus.section"].sudo()
        from ..tools import llm
        self._say("Curso de inglés: 10 semanas · 4 sesiones de 2 h por semana (cuestionario inicial, presentación, lectura, "
                  "video y cuestionario final) + taller conversacional semanal con el docente.", 28, "structure")
        d0 = fields.Date.to_date(p.get("date_start")) or fields.Date.context_today(self)
        d0 = d0 + timedelta(days=(7 - d0.weekday()) % 7)  # lunes
        d1 = d0 + timedelta(weeks=WEEKS, days=-1)
        course, tmp = self._create_structure(syl, cert, p)
        course.section_ids.unlink()
        course.write({"hours": 100, "date_start": d0, "date_end": d1,
                      "subtitle": ("%s · 10 semanas · 40 sesiones · 100 horas" % (syl.get("nivel") or "Inglés"))[:200]})
        self.course_id = course
        level = ""
        m = re.search(r"\b(A1|A2|B1|B2|C1|C2)\b", " ".join([syl.get("asignatura") or "", syl.get("texto") or ""][:2]))
        level = m.group(1) if m else "A1"
        conf = agent.bulk_conf() if self.economy else agent._llm_conf()
        workers = max(1, llm.PROVIDERS.get(conf["provider"], {}).get("parallel", 1))
        if conf["provider"] == "anthropic":
            workers = 6
        # 1. plan de 10 semanas
        self._say("Diseñando el plan de las 10 semanas (nivel %s)…" % level, 30, "content")
        plan_prompt = self._en_plan_prompt(syl)
        with ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(lambda: agent._json_call(conf, EN_SYSTEM, plan_prompt, "el plan de 10 semanas",
                                                     max_tokens=12000, retry_hint="sé más conciso."))
            self._en_wait([fut])
            try:
                raw_plan = fut.result()
            except Exception as err:  # noqa: BLE001
                _logger.exception("Plan de inglés")
                self._say("⚠️ No se pudo generar el plan con IA (%s); se usa uno base del syllabus." % str(err)[:150])
                raw_plan = None
        plan = self._en_clean_plan(raw_plan, syl)
        # 2. estructura
        intro = Section.create({"course_id": course.id, "sequence": 0, "name": "Inicio",
                                "objective": "Bienvenida, guía del estudiante y Tutor móvil por WhatsApp.",
                                "date_start": d0, "date_end": d0})
        sections, seqn = {}, 1
        for wk in plan:
            ws = d0 + timedelta(weeks=wk["numero"] - 1)
            for s in range(1, SESSIONS + 1):
                day = ws + timedelta(days=s - 1)
                sections[(wk["numero"], s)] = Section.create({
                    "course_id": course.id, "sequence": seqn,
                    "name": ("Semana %d · Sesión %d – %s" % (wk["numero"], s, wk["sesiones"][s - 1]["titulo"]))[:180],
                    "objective": wk["sesiones"][s - 1].get("objetivo") or wk["objetivo"], "date_start": day, "date_end": day})
                seqn += 1
            sections[(wk["numero"], 0)] = Section.create({
                "course_id": course.id, "sequence": seqn,
                "name": ("Semana %d · Taller conversacional con el docente" % wk["numero"])[:180],
                "objective": wk["taller"].get("objetivo") or "", "date_start": ws + timedelta(days=4),
                "date_end": ws + timedelta(days=6)})
            seqn += 1
        close = Section.create({"course_id": course.id, "sequence": seqn, "name": "Cierre",
                                "objective": "Autoevaluación y plan de continuidad.", "date_start": d1, "date_end": d1})
        self._say("Estructura lista: %d secciones (10 semanas × 4 sesiones + 10 talleres)." % (len(sections) + 2), 33)
        # 3. contenido de las 40 sesiones
        tasks = [(wk["numero"], s) for wk in plan for s in range(1, SESSIONS + 1)]
        prompts = {t: self._en_session_prompt(syl, plan[t[0] - 1], t[1], level) for t in tasks}
        self._say("Generando el contenido de %d sesiones con %s…" % (len(tasks), self.provider or "IA"), 34, "content")

        def work(t):
            try:
                return agent._json_call(conf, EN_SYSTEM, prompts[t], "la semana %d sesión %d" % t, max_tokens=12000,
                                        retry_hint="usa 6 diapositivas, 6 escenas, lectura de 400 palabras y 4 preguntas por cuestionario.")
            except Exception as err:  # noqa: BLE001
                return {"_error": str(err)[:300]}

        results = {}
        todo = list(tasks)
        for rnd, nw in enumerate((min(workers, 4), 3, 2)):
            if not todo:
                break
            if rnd:
                self._say("Reintentando %d sesión(es) que la IA no devolvió (ronda %d)…" % (len(todo), rnd + 1))
            with ThreadPoolExecutor(max_workers=max(1, min(nw, len(todo)))) as ex:
                futs = {t: ex.submit(work, t) for t in todo}
                self._en_wait(list(futs.values()), total=len(todo), base=34 + 16 * rnd, span=16,
                              label="Sesiones listas (ronda %d):" % (rnd + 1))
                for t, f in futs.items():
                    results[t] = f.result()
            todo = [t for t in todo if results[t].get("_error")]
        results = [results[t] for t in tasks]
        agent._remember_model(conf)
        # 4. lecciones
        for t, data in zip(tasks, results):
            wk = plan[t[0] - 1]
            sec = sections[t]
            title = wk["sesiones"][t[1] - 1]["titulo"]
            if data.get("_error"):
                self._say("⚠️ Semana %d sesión %d: la IA falló (%s); se crea con el plan base." % (t[0], t[1], data["_error"][:120]))
                data = {"presentacion": [{"layout": "portada", "title": title[:60], "subtitle": wk["tema"][:150],
                                          "points": [wk["sesiones"][t[1] - 1].get("objetivo") or wk["objetivo"] or title],
                                          "narration": "Welcome. Today we work on %s." % title}]}
            self._en_session_lessons(sec, wk, t[1], data, title)
        Lesson = self.env["campus.lesson"].sudo()
        for wk in plan:
            sec = sections[(wk["numero"], 0)]
            sat = (d0 + timedelta(weeks=wk["numero"] - 1, days=5))
            Lesson.create({"section_id": sec.id, "sequence": 1, "lesson_type": "sesion_virtual", "duration_min": 120,
                           "name": "Taller conversacional con el docente – %s" % wk["taller"]["titulo"][:120],
                           "summary": "2 horas de conversación guiada con el docente.",
                           "content": self._en_workshop_html(wk), "ai_guide": self._en_workshop_html(wk),
                           "session_datetime": datetime.combine(sat, time(13, 0)),
                           "meeting_url": p.get("meeting_url") or False})
        self._say("Creando inicio (Tutor móvil, guía) y cierre…", 90, "frame")
        self._en_frame(course, intro, close, syl, plan)
        # 5. cierre del trabajo (igual que el flujo general)
        if self.roster_students or self.roster_teachers:
            self._say("Cargando la hoja de estudiantes y docentes… " + self._import_rosters(course), 91)
        course.sources_html = self._sources_html(syl, research, cert)
        if p.get("student_ids"):
            course.enroll_users(self.env["res.users"].browse(p["student_ids"]))
        course.ai_log = (self.log or "")[-8000:]
        if target:
            self._say("Reemplazando el contenido de «%s» por el nuevo (inscripciones y docentes se conservan)…" % target.name, 97)
            target.sudo().question_ids.write({"section_id": False})
            course = self._swap_into(target, course)
        self.write({"state": "done", "date_done": fields.Datetime.now()})
        self._say("✅ Curso listo: %d lecciones y %d preguntas. Revísalo y publícalo." % (
            len(course.lesson_ids), len(course.question_ids)), 100, "sources")
        return True

    def _run_english_repair(self):
        """Regenera solo las sesiones indicadas (semana, sesion) de un curso de ingles ya creado."""
        self.ensure_one()
        from ..tools import llm
        agent = self.env["campus.ai.agent"].sudo()
        p = self.params or {}
        course = self.env["campus.course"].sudo().browse(int(p.get("course_id") or 0))
        pairs = [(int(a), int(b)) for a, b in (p.get("repair_sessions") or [])]
        self.write({"course_id": course.id, "state": "running"})
        conf = agent.bulk_conf() if self.economy else agent._llm_conf()
        workers = 6 if conf["provider"] == "anthropic" else max(1, llm.PROVIDERS.get(conf["provider"], {}).get("parallel", 1))
        level = "A1"
        for lv in ("A1", "A2", "B1", "B2", "C1", "C2"):
            if lv in (course.name or ""):
                level = lv
                break

        def find_sec(n, s):
            pre = "Semana %d · Sesión %d " % (n, s)
            return course.section_ids.filtered(lambda x: (x.name or "").startswith(pre))[:1]

        def week_of(n):
            ses = []
            for s in range(1, SESSIONS + 1):
                sec = find_sec(n, s)
                title = (sec.name or "").split(" – ", 1)[-1] if sec else "Sesión %d" % s
                ses.append({"titulo": title, "objetivo": (sec.objective or "") if sec else "", "enfoque": ""})
            return {"numero": n, "tema": "Semana %d" % n, "objetivo": ses[0]["objetivo"], "gramatica": [],
                    "vocabulario": [], "sesiones": ses,
                    "taller": {"titulo": "", "objetivo": "", "agenda": [], "dialogos": [], "evaluacion": ""}}

        tasks = [t for t in pairs if find_sec(*t)]
        wks = {n: week_of(n) for n in set(t[0] for t in tasks)}
        prompts = {t: self._en_session_prompt({"asignatura": "Inglés"}, wks[t[0]], t[1], level) for t in tasks}
        self._say("Reparando %d sesión(es) con contenido base en «%s»…" % (len(tasks), course.name), 5, "content")

        def work(t):
            try:
                return agent._json_call(conf, EN_SYSTEM, prompts[t], "la semana %d sesión %d" % t, max_tokens=12000,
                                        retry_hint="usa 6 diapositivas, 6 escenas, lectura de 400 palabras y 4 preguntas por cuestionario.")
            except Exception as err:  # noqa: BLE001
                return {"_error": str(err)[:300]}

        results = {}
        todo = list(tasks)
        for rnd, nw in enumerate((min(workers, 3), 2, 1)):
            if not todo:
                break
            if rnd:
                self._say("Reintentando %d sesión(es) (ronda %d)…" % (len(todo), rnd + 1))
            with ThreadPoolExecutor(max_workers=max(1, min(nw, len(todo)))) as ex:
                futs = {t: ex.submit(work, t) for t in todo}
                self._en_wait(list(futs.values()), total=len(todo), base=10 + 25 * rnd, span=25,
                              label="Sesiones listas (ronda %d):" % (rnd + 1))
                for t, f in futs.items():
                    results[t] = f.result()
            todo = [t for t in todo if results[t].get("_error")]
        agent._remember_model(conf)
        ok = 0
        for t in tasks:
            data = results.get(t) or {}
            if data.get("_error"):
                self._say("⚠️ Semana %d sesión %d: sigue sin respuesta de la IA; se conserva el contenido anterior." % t)
                continue
            sec = find_sec(*t)
            sec.lesson_ids.unlink()
            course.question_ids.filtered(lambda q: q.section_id == sec).unlink()
            title = (sec.name or "").split(" – ", 1)[-1]
            self._en_session_lessons(sec, wks[t[0]], t[1], data, title)
            ok += 1
        self.write({"state": "done", "date_done": fields.Datetime.now(), "progress": 100})
        self._say("✅ Reparación lista: %d de %d sesiones actualizadas en «%s»." % (ok, len(tasks), course.name), 100, "sources")
        return True
