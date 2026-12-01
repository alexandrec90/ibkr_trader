import { type FormEvent, useCallback, useEffect, useRef, useState } from 'react'

import {
  cancelTask,
  fetchJson,
  startTask,
  type TaskCatalog,
  type TaskLog,
  type TaskRun,
  type TaskSpec,
} from '../api.ts'
import { when } from '../format.ts'
import { useFetch } from '../useFetch.ts'

/** How often a running task's log is polled. */
export const POLL_MS = 1500

/** `#/tasks?task=snapshot-monthly` -> "snapshot-monthly": other pages link straight to one. */
export function taskFromHash(hash: string): string | undefined {
  const query = hash.split('?')[1]
  return query ? (new URLSearchParams(query).get('task') ?? undefined) : undefined
}

function defaults(spec: TaskSpec): Record<string, string> {
  return Object.fromEntries(spec.params.map((p) => [p.name, p.default]))
}

const STATUS_CLASS: Record<TaskRun['status'], string> = {
  running: '',
  succeeded: 'pos',
  failed: 'neg',
  cancelled: 'neg',
}

function RunForm({
  tasks,
  initial,
  busy,
  onStarted,
}: {
  tasks: TaskSpec[]
  initial: string | undefined
  busy: boolean
  onStarted: (run: TaskRun) => void
}) {
  const [taskId, setTaskId] = useState(
    () => tasks.find((t) => t.id === initial)?.id ?? tasks[0]?.id ?? '',
  )
  const spec = tasks.find((t) => t.id === taskId)
  const [values, setValues] = useState<Record<string, string>>(() => (spec ? defaults(spec) : {}))
  const [sending, setSending] = useState(false)
  const [error, setError] = useState<string>()

  const choose = (id: string) => {
    setTaskId(id)
    const next = tasks.find((t) => t.id === id)
    setValues(next ? defaults(next) : {})
    setError(undefined)
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setSending(true)
    setError(undefined)
    try {
      onStarted(await startTask(taskId, values))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      setSending(false)
    }
  }

  const groups = [...new Set(tasks.map((t) => t.group))]
  return (
    <form className="plan" onSubmit={submit}>
      <label>
        Task
        <select aria-label="Task" value={taskId} onChange={(e) => choose(e.target.value)}>
          {groups.map((group) => (
            <optgroup key={group} label={group}>
              {tasks
                .filter((t) => t.group === group)
                .map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.label}
                  </option>
                ))}
            </optgroup>
          ))}
        </select>
      </label>
      {spec?.params.map((p) => (
        <label key={p.name} title={p.help || undefined}>
          {p.label}
          {p.kind === 'choice' ? (
            <select
              aria-label={p.label}
              value={values[p.name] ?? ''}
              onChange={(e) => setValues((v) => ({ ...v, [p.name]: e.target.value }))}
            >
              {p.choices.map((c) => (
                <option key={c}>{c}</option>
              ))}
            </select>
          ) : (
            <input
              aria-label={p.label}
              type={p.kind === 'date' ? 'date' : 'text'}
              required={p.required}
              placeholder={p.help}
              value={values[p.name] ?? ''}
              onChange={(e) => setValues((v) => ({ ...v, [p.name]: e.target.value }))}
            />
          )}
        </label>
      ))}
      <button className="primary" type="submit" disabled={busy || sending || !spec}>
        {busy ? 'A task is running…' : 'Run'}
      </button>
      {spec && <p className="sub task-description">{spec.description}</p>}
      {error && <p className="error">{error}</p>}
    </form>
  )
}

/** One run's log, appended from the last byte read while it runs. */
function RunLog({ run, onChange }: { run: TaskRun; onChange: (run: TaskRun) => void }) {
  const [text, setText] = useState('')
  const [error, setError] = useState<string>()
  const offset = useRef(0)
  const pre = useRef<HTMLPreElement>(null)
  const running = run.status === 'running'

  // Keyed on the run id by the page, so a different run mounts afresh at offset 0.
  useEffect(() => {
    let live = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const poll = async () => {
      try {
        const chunk = await fetchJson<TaskLog>(
          `/api/tasks/runs/${run.id}/log?offset=${offset.current}`,
        )
        if (!live) return
        offset.current = chunk.offset
        if (chunk.text) setText((t) => t + chunk.text)
        if (chunk.run.status !== run.status) onChange(chunk.run)
        // Keep reading while it runs, and once more if this chunk was not the whole tail.
        if (chunk.run.status === 'running' || chunk.text) timer = setTimeout(poll, POLL_MS)
      } catch (reason) {
        if (live) setError(reason instanceof Error ? reason.message : String(reason))
      }
    }
    void poll()
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [run.id, run.status, onChange])

  useEffect(() => {
    const el = pre.current
    if (el) el.scrollTop = el.scrollHeight
  }, [text])

  const stop = async () => {
    try {
      onChange(await cancelTask(run.id))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    }
  }

  return (
    <section className="card">
      <div className="row">
        <h2>
          {run.label} <span className={`badge ${STATUS_CLASS[run.status]}`}>{run.status}</span>
        </h2>
        {running && (
          <button type="button" onClick={stop}>
            Stop
          </button>
        )}
      </div>
      <p className="sub">
        Started {when(run.started)}
        {run.finished && ` · finished ${when(run.finished)}`}
        {run.exit_code !== null && ` · exit ${run.exit_code}`} · log <code>{run.log}</code>
      </p>
      {error && <p className="error">{error}</p>}
      <pre ref={pre} className="log" aria-label="task output">
        {text || (running ? 'Waiting for output…' : '')}
      </pre>
    </section>
  )
}

export function TasksPage() {
  const catalog = useFetch<TaskCatalog>('/api/tasks')
  const [selected, setSelected] = useState<TaskRun>()
  const runs = catalog.data?.runs ?? []
  const busy = runs.some((r) => r.status === 'running') || selected?.status === 'running'
  const shown = selected ?? runs[0]

  const { reload } = catalog
  // Stable, so the log's polling effect does not restart on every render.
  const changed = useCallback(
    (run: TaskRun) => {
      setSelected(run)
      reload()
    },
    [reload],
  )

  return (
    <>
      <section className="card">
        <h2>Tasks</h2>
        <p className="sub">
          Run the project&apos;s scripts and commands here instead of a terminal. One runs at a
          time, from the repository root; output is kept under <code>logs/ui-tasks/</code>. The
          paper-trading loop is not offered: nothing here places an order.
        </p>
        {catalog.error && <p className="error">{catalog.error}</p>}
        {catalog.data && (
          <RunForm
            tasks={catalog.data.tasks}
            initial={taskFromHash(window.location.hash)}
            busy={busy}
            onStarted={changed}
          />
        )}
      </section>
      {shown && <RunLog key={shown.id} run={shown} onChange={changed} />}
      {runs.length > 0 && (
        <section className="card">
          <h2>Recent runs</h2>
          <p className="sub">Kept until the UI restarts; the logs stay on disk.</p>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Task</th>
                  <th>Status</th>
                  <th>Started</th>
                  <th>Command</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((r) => (
                  <tr
                    key={r.id}
                    className={r.id === shown?.id ? 'selected' : undefined}
                    onClick={() => setSelected(r)}
                    style={{ cursor: 'pointer' }}
                  >
                    <td>{r.label}</td>
                    <td className={STATUS_CLASS[r.status]}>{r.status}</td>
                    <td>{when(r.started)}</td>
                    <td>
                      <code>{r.command}</code>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </>
  )
}
