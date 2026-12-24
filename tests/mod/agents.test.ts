// windvane: a subagent starts with the project's rules and the past mistakes
// for the files its prompt names, as the engine renders them, handed to it as
// context with its start (SubagentStart). The Agent call itself passes on as
// the model wrote it. An empty brief, a failed engine run and a fork give no
// context; a burst of calls inside the cache window costs one engine run.
//
// The test's hooks are the engine's bottom: op events answer { value },
// tool.call answers { result }, classic.SubagentStart answers {}.
import type { On } from 'claude-code'
import type { Engine } from 'claude-code/testing'
import { expect, test } from 'claude-code/testing'

const SID = 'aaaaaaaa-0000-4000-8000-00000000000b'
const RULES = ['Rules (2, proj):', '  [r1] never push without the word', '  [r2] trash over rm']
const MISTAKES = ['AUTO-CHECK: Past mistakes with src/loader.py:', '  - loader.py read the whole file']

type Run = { argv: readonly string[]; cwd?: string; env?: Record<string, string> }

function bottom(on: On, called: string[]) {
  on('tool.call', ($, e) => {
    called.push(String((e as unknown as { prompt?: string }).prompt))
    return { result: { content: [{ type: 'text', text: 'agent done' }] } }
  })
  on('classic.SubagentStart', () => ({}))
}

function engine(on: On, answer: () => object, runs: Run[], called: string[]) {
  const env: Record<string, string> = { WINDVANE_PYTHON: 'C:/venv/python.exe', WINDVANE_DIR: 'C:/tmp/windvane-agents-store' }
  on('env.get', ($, e) => ({ value: env[e.name] }))
  on('session.id', () => ({ value: SID }))
  on('session.cwd', () => ({ value: 'E:/demo/proj' }))
  on('ui.log', () => ({ value: undefined }))
  on('process.run', ($, e) => {
    runs.push({ argv: e.argv, cwd: e.init?.cwd, env: e.init?.env })
    return { value: { exitCode: 0, stdout: JSON.stringify(answer()), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  bottom(on, called)
}

// One Agent call and its subagent's start: the context the start hands over.
async function launch($: Engine, call: { prompt: string; subagent_type?: string; tool_use_id?: string }, type = call.subagent_type ?? 'general-purpose') {
  await $.tool.call({ tool: 'Agent', description: 'task', ...call } as never)
  const out = await $.classic.SubagentStart({ agent_id: `agent-${Math.random()}`, agent_type: type })
  return (out.additionalContext ?? []).join('\n')
}

test('the brief reaches the subagent with its start, file mistakes included', async ($, on) => {
  const runs: Run[] = []
  const called: string[] = []
  engine(on, () => ({ rules: RULES, files: { 'src/loader.py': MISTAKES }, checkpoint: [] }), runs, called)

  const prompt = 'Fix the cache bug in src/loader.py (see https://example.com/a.py).'
  const context = await launch($, { prompt })

  expect(runs.length).toBe(1)
  expect(runs[0]!.argv.slice(0, 3)).toEqual(['C:/venv/python.exe', '-m', 'windvane.brief'])
  // The engine package inside the plugin, the store and the session ride in env.
  expect(runs[0]!.env?.PYTHONPATH).toMatch(/^(?:[A-Za-z]:)?\/[^\\\r\n]+$/)
  expect(runs[0]!.env?.WINDVANE_DIR).toBe('C:/tmp/windvane-agents-store')
  expect(runs[0]!.env?.CLAUDE_CODE_SESSION_ID).toBe(SID)
  expect(runs[0]!.argv).toContain('--json')
  expect(runs[0]!.argv.join(' ')).toContain(`--project E:/demo/proj --session ${SID}`)
  // Files go last, the URL's path is not one of them.
  expect(runs[0]!.argv.slice(-2)).toEqual(['--files', 'src/loader.py'])

  expect(context).toBe('<windvane-brief>\n' + RULES.join('\n') + '\n\n' + MISTAKES.join('\n') + '\n</windvane-brief>')
  // The call itself ran as the model wrote it: auto mode reviewed that call.
  expect(called).toEqual([prompt])

  // A second call inside the window, same file: no second engine run.
  expect(await launch($, { prompt: 'Review src/loader.py.', subagent_type: 'Explore' })).toContain(MISTAKES[1]!)
  expect(runs.length).toBe(1)

  // A fork inherits the conversation: no context, no run.
  expect(await launch($, { prompt: 'look at src/loader.py', subagent_type: 'fork' })).toBe('')
  expect(runs.length).toBe(1)
})

test('each start takes the oldest pending call of its own type', async ($, on) => {
  const runs: Run[] = []
  const called: string[] = []
  engine(on, () => ({ rules: RULES, files: { 'src/a.py': ['A mistakes'], 'src/b.py': ['B mistakes'] }, checkpoint: [] }), runs, called)

  await $.tool.call({ tool: 'Agent', description: 'a', prompt: 'Fix src/a.py.', subagent_type: 'Explore' } as never)
  await $.tool.call({ tool: 'Agent', description: 'b', prompt: 'Fix src/b.py.' } as never)
  const b = await $.classic.SubagentStart({ agent_id: 'b1', agent_type: 'general-purpose' })
  const a = await $.classic.SubagentStart({ agent_id: 'a1', agent_type: 'Explore' })
  expect(b.additionalContext!.join('\n')).toContain('B mistakes')
  expect(b.additionalContext!.join('\n')).not.toContain('A mistakes')
  expect(a.additionalContext!.join('\n')).toContain('A mistakes')
})

test('a start with no call seen still gets the rules', async ($, on) => {
  const runs: Run[] = []
  engine(on, () => ({ rules: RULES, files: {}, checkpoint: [] }), runs, [])

  const out = await $.classic.SubagentStart({ agent_id: 'x1', agent_type: 'Plan' })
  expect(out.additionalContext!.join('\n')).toContain(RULES[1]!)
  expect(runs[0]!.argv).not.toContain('--files')
})

test('an empty brief gives no context', async ($, on) => {
  const runs: Run[] = []
  const called: string[] = []
  engine(on, () => ({ rules: [], files: {}, checkpoint: [] }), runs, called)

  expect(await launch($, { prompt: 'Summarize the README.' })).toBe('')
  expect(runs.length).toBe(1)
  expect(runs[0]!.argv).not.toContain('--files') // no file named: rules only
  expect(called).toEqual(['Summarize the README.'])
})

test('a failed engine run gives no context', async ($, on) => {
  const called: string[] = []
  on('env.get', ($, e) => ({ value: e.name === 'USERPROFILE' ? 'C:/Users/nobody' : undefined }))
  on('session.id', () => ({ value: SID }))
  on('session.cwd', () => ({ value: 'E:/demo/proj' }))
  const logged: string[] = []
  on('ui.log', ($, e) => {
    logged.push(JSON.stringify(e))
    return { value: undefined }
  })
  let python = ''
  on('process.run', ($, e) => {
    python = e.argv[0] ?? ''
    return { value: { exitCode: 1, stdout: '', stderr: 'No module named windvane', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  bottom(on, called)

  expect(await launch($, { prompt: 'Do the thing.' })).toBe('')
  expect(python).toBe('python') // no WINDVANE_PYTHON, no python option: PATH's python
  expect(called).toEqual(['Do the thing.'])
  expect(logged.join('\n')).toContain('No module named windvane')
})

test('the python option names the interpreter; WINDVANE_PYTHON wins over it', { options: { python: 'D:/py/python.exe' } }, async ($, on) => {
  const runs: Run[] = []
  let envPython: string | undefined
  on('env.get', ($, e) => ({ value: e.name === 'WINDVANE_PYTHON' ? envPython : undefined }))
  on('session.id', () => ({ value: SID }))
  on('session.cwd', () => ({ value: 'E:/demo/proj' }))
  on('ui.log', () => ({ value: undefined }))
  on('process.run', ($, e) => {
    runs.push({ argv: e.argv })
    return { value: { exitCode: 0, stdout: JSON.stringify({ rules: [], files: {}, checkpoint: [] }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  bottom(on, [])

  await launch($, { prompt: 'One.' })
  expect(runs[0]!.argv[0]).toBe('D:/py/python.exe')
  // A file the cache has not seen runs the engine again.
  envPython = 'C:/env/python.exe'
  await launch($, { prompt: 'Look at src/b.py.' })
  expect(runs[1]!.argv[0]).toBe('C:/env/python.exe')
})

test('a brief served from the cache still logs the memories it carried', async ($, on) => {
  const runs: Run[] = []
  const shown = { rules: [{ id: 'r1', category: 'rule', source: null }], files: { 'src/loader.py': [{ id: 'm1', category: 'mistake', source: 'session_mining' }] } }
  engine(on, () => ({ rules: RULES, files: { 'src/loader.py': MISTAKES }, checkpoint: [], shown, project: 'e:/demo/proj' }), runs, [])

  await launch($, { prompt: 'Fix src/loader.py.', tool_use_id: 'toolu_1' })
  expect(runs.length).toBe(1)
  // The engine run logs what it carried: the call's id rides along.
  expect(runs[0]!.argv.join(' ')).toContain('--call toolu_1')

  await launch($, { prompt: 'Review src/loader.py.', tool_use_id: 'toolu_2' })
  // Served from the cache: no brief run, but one log run with both blocks' ids.
  expect(runs.length).toBe(2)
  const argv = runs[1]!.argv
  expect(argv.slice(1, 4)).toEqual(['-m', 'windvane.shown', 'brief'])
  expect(argv.join(' ')).toContain('--call toolu_2')
  const entries = JSON.parse(argv[argv.indexOf('--entries') + 1]!) as { id: string }[]
  expect(entries.map(e => e.id)).toEqual(['r1', 'm1'])
})
