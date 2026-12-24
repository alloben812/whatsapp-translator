// Шаблон многоагентного прогона для инструмента Workflow. Скопировать в дом
// активности, заменить ЗАГЛАВНЫЕ места. Правила, которые шаблон закрепляет:
// бюджет и его учёт (budget), базовый путь через args, одна единица работы на
// агента, судьи плюс критик расхождений, запись того, что отброшено.
// Ограничения инструмента: в скрипте нет файловой системы, часов и случайности;
// runId и команду возобновления после запуска записывает в HANDOFF оператор.
export const meta = {
  name: 'ИМЯ-ПРОГОНА',
  description: 'ОДНА СТРОКА: что делает прогон и что лежит на выходе',
  phases: [
    { title: 'Разведка', detail: 'параллельные читатели по зонам' },
    { title: 'Синтез', detail: 'один агент собирает карту' },
    { title: 'Проверка', detail: 'скептики по кандидатам' },
    { title: 'Критик', detail: 'разбор расхождений судей' },
  ],
}

// args: wt, today, maxAgents (all child calls), usedCalls, models by role.
// For the Workflow hook also pass budgetFile, approval, task, contract, client,
// scope, estimate. The host output-token directive is independent.
const cfg = args || {}
const WT = cfg.wt || '.'
const TODAY = cfg.today || 'ДАТА-НЕ-ПЕРЕДАНА'
const models = cfg.models || {}
const cap = cfg.maxAgents
const paid = cfg.usedCalls === undefined ? 0 : cfg.usedCalls
let left = Number.isSafeInteger(cap) && Number.isSafeInteger(paid) && paid >= 0 ? cap - paid : 0
const initial = left
let position = 0
let cached = 0
const failures = []
const COMMON = `Репозиторий: ${WT}. Сегодня ${TODAY}. Работаешь только на чтение.
Каждое утверждение с путём к файлу и строкой. Факты проверяй по git и файлам;
сводные файлы и HANDOFF могут быть устаревшими и доказательством не считаются. У каждого источника
укажи дату и пометку «снимок» или «живое». Не выдумывай: чего нет в файлах,
того нет. Отвечай по-русски.`

const FINDINGS = {
  type: 'object',
  properties: {
    items: { type: 'array', items: { type: 'object', properties: {
      claim: { type: 'string' }, evidence: { type: 'string' }, source_date: { type: 'string' } },
      required: ['claim', 'evidence'] } },
    files_read: { type: 'array', items: { type: 'string' } },
  },
  required: ['items', 'files_read'],
}
const VERDICT = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['confirmed', 'refuted', 'unknown'] },
    confidence: { type: 'string', enum: ['низкая', 'средняя', 'высокая'] },
    reasoning: { type: 'string' },
    corrections: { type: 'array', items: { type: 'string' } },
    evidence_files: { type: 'array', items: { type: 'string' } },
  },
  required: ['status', 'confidence', 'reasoning', 'corrections', 'evidence_files'],
}
const CRITIC = {
  type: 'object',
  properties: {
    contradictions: { type: 'array', items: { type: 'string' } },
    stale_sources: { type: 'array', items: { type: 'string' } },
    gaps: { type: 'array', items: { type: 'string' } },
    verdict: { type: 'string', enum: ['checked', 'unresolved'] },
  },
  required: ['contradictions', 'stale_sources', 'gaps', 'verdict'],
}

const ZONES = [
  { key: 'ЗОНА-1', prompt: 'ЧТО ЧИТАТЬ И ЧТО ВЫЯСНИТЬ' },
  { key: 'ЗОНА-2', prompt: 'ЧТО ЧИТАТЬ И ЧТО ВЫЯСНИТЬ' },
]
const LENSES = ['Есть ли доказательства и независимые источники?', 'Нет ли противоречий и пропущенных ограничений?']
const minimum = ZONES.length + 1 + LENSES.length + 1
function stopped(reason) {
  log(reason)
  return { complete: false, reason, calls: initial - left, positions: position, failures }
}
if (cfg.estimate !== undefined || cfg.budgetFile !== undefined) {
  if (!Number.isSafeInteger(cfg.estimate?.calls) || left > cfg.estimate.calls) {
    return stopped('Прогноз не покрывает доступные вызовы. Сверьте лимит и резерв до старта.')
  }
}
// resumeFromRunId lives on the tool, outside args. Repeat the original plan
// in args; firstUncached > 1 asserts a confirmed, identical cached prefix.
const replay = cfg.positions !== undefined || cfg.firstUncached !== undefined || cfg.resumeFromRunId
if (replay) {
  const first = cfg.firstUncached === undefined ? 1 : cfg.firstUncached
  if (!Number.isSafeInteger(cfg.positions) || !Number.isSafeInteger(first) ||
      first < 1 || first > cfg.positions || first - 1 > paid ||
      cfg.positions < minimum || (cfg.positions - minimum) % LENSES.length !== 0 ||
      cfg.positions - first + 1 > left) {
    return stopped('Недостаточный или неизвестный резерв повтора')
  }
  cached = first - 1
}
const planned = replay ? cfg.positions : initial
if (planned < minimum) return stopped('Бюджет меньше минимума обязательных фаз: ' + minimum)
// Personal profile. Put only explicit, approved client model names here.
const allowed = ['haiku','sonnet']
if (['reader','synthesis','judge','critic'].some(role => !allowed.includes(models[role]))) {
  return stopped('Укажите разрешённые модели по ролям: haiku или sonnet')
}

// Optional exact count when every item is mandatory. Keep exploratory runs separate.
const required = cfg.requiredCandidates
if (required !== undefined) {
  if (!Number.isSafeInteger(required) || required < 1) {
    return stopped('Не задано корректное число обязательных позиций')
  }
  const needed = ZONES.length + 2 + LENSES.length * required
  if (!Number.isSafeInteger(needed) || planned < needed || (replay && planned !== needed)) {
    return stopped('Для полного плана нужно позиций: ' + needed + '. Сверьте предел и повтор.')
  }
}

async function call(role, label, stage, schema, prompt) {
  const hit = position < cached
  if (position >= planned || (!hit && (left <= 0 || (budget.total != null && budget.remaining() <= 0)))) {
    failures.push(label)
    return null
  }
  position++
  if (!hit) left-- // issue synchronously, including failed attempts
  try {
    const value = await agent(COMMON + '\n\n' + prompt, { model: models[role], label, phase: stage, schema })
    if (value == null) failures.push(label)
    return value
  } catch (error) {
    failures.push(label)
    return null
  }
}

function evidence(list) {
  return Array.isArray(list) && list.length > 0 && list.every(v => typeof v === 'string' && v.trim())
}
function findings(result) {
  return result && evidence(result.files_read) && Array.isArray(result.items) &&
    result.items.length > 0 && result.items.every(item => item && evidence([item.claim, item.evidence]))
}

phase('Разведка')
const scouting = await parallel(ZONES.map(z => () =>
  call('reader', z.key, 'Разведка', FINDINGS, z.prompt)))
if (scouting.some(x => !findings(x))) return { ...stopped('Разведка не завершена'), scouting }

phase('Синтез')
const synth = await call('synthesis', 'синтез', 'Синтез', FINDINGS,
  'Собери проверяемые утверждения из фактов. ' + JSON.stringify(scouting))
if (!findings(synth)) return { ...stopped('Нет кандидатов'), scouting, synth }

if (required !== undefined && synth.items.length !== required) {
  return { ...stopped('Изменилось число обязательных позиций'), scouting, synth }
}

// Reserve one slot for the critic. Never run half a panel.
const panels = Math.floor((planned - position - 1) / LENSES.length)
if (replay && synth.items.length < panels) return stopped('Состав повтора изменился')
const candidates = synth.items.slice(0, panels)
const dropped = synth.items.slice(candidates.length)
phase('Проверка')
const judged = await parallel(candidates.map(c => async () => {
  const votes = await parallel(LENSES.map((lens, i) => () =>
    call('judge', 'проверка ' + (i+1), 'Проверка', VERDICT,
      lens + ' По данным выбери confirmed, refuted или unknown. Недостаточно данных = unknown. ' + JSON.stringify(c))))
  return { candidate: c, votes }
}))

phase('Критик')
const critic = await call('critic', 'критик', 'Критик', CRITIC,
  'Сверь с первоисточниками, включая контрольный пример при единогласии. Разбери расхождения и пробелы. При сомнениях верни unresolved. ' + JSON.stringify(judged))
const unresolved = judged.some(j => !j || j.votes.some(v => !v || !['confirmed', 'refuted'].includes(v.status) ||
  !evidence(v.evidence_files) || v.status !== j.votes[0].status))
return { scouting, synth, judged, critic, dropped, calls: initial-left, positions: position, failures,
  complete: Boolean(critic && critic.verdict === 'checked' && [critic.gaps, critic.contradictions, critic.stale_sources].every(a => Array.isArray(a) && a.length === 0) && !failures.length && !dropped.length && !unresolved) }
// complete records phase coverage only. Independent acceptance remains separate.
