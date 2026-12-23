import { useEffect, useRef, useState } from 'react'
import {
  AlertTriangle, Bot, CheckCircle2, ChevronDown, ChevronRight, Loader2, Play, Wrench, X,
} from 'lucide-react'
import { apiFetch } from './api'
import { readSse } from './sse'

/**
 * Agent 面板：把后端"模型自选工具"的循环搬到界面上。
 *
 * - 左侧：提问 + 步数上限 + 答案；下方是每一步的工具调用轨迹（工具名、参数、是否成功、观察摘要）
 * - 右侧：GET /api/tools 拿到的工具清单（JSON Schema 的参数名与必填项），说明模型能调什么
 */

const STOP_REASON_TEXT = {
  answered: '它自己给出了答案',
  model_text: '没查资料，直接回答',
  max_steps: '步数用完',
}

const PLAN_STATUS_TEXT = { pending: '待执行', in_progress: '进行中', done: '已完成', failed: '失败' }
const PLAN_STATUS_COLOR = { pending: '#8d87a8', in_progress: '#6c4bd8', done: '#1f8a5f', failed: '#c2410c' }

function pretty(value) {
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function Observation({ value }) {
  const [open, setOpen] = useState(false)
  const text = typeof value === 'string' ? value : pretty(value)
  const preview = text.length > 220 ? `${text.slice(0, 220)}…` : text

  return (
    <div style={{ marginTop: '6px' }}>
      <pre style={{
        margin: 0, background: '#fbfaff', border: '1px solid #f1eefb', borderRadius: '8px',
        padding: '8px 10px', fontSize: '11.5px', color: '#4a4566', whiteSpace: 'pre-wrap',
        wordBreak: 'break-word', maxHeight: open ? '320px' : '96px', overflowY: 'auto',
      }}>
        {open ? text : preview}
      </pre>
      {text.length > 220 && (
        <button
          type="button"
          onClick={() => setOpen(!open)}
          style={{
            border: 'none', background: 'transparent', color: '#6c4bd8', fontSize: '11.5px',
            cursor: 'pointer', padding: 0, marginTop: '4px',
          }}
        >
          {open ? '收起' : '展开完整内容'}
        </button>
      )}
    </div>
  )
}

function StepItem({ step, index }) {
  const [open, setOpen] = useState(index === 0)
  return (
    <div style={{ border: '1px solid #f1eefb', borderRadius: '10px', padding: '10px 12px', background: '#fff' }}>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        style={{
          display: 'flex', alignItems: 'center', gap: '8px', width: '100%', border: 'none',
          background: 'transparent', cursor: 'pointer', padding: 0, textAlign: 'left',
        }}
      >
        {open ? <ChevronDown size={14} color="#8d87a8" /> : <ChevronRight size={14} color="#8d87a8" />}
        <span style={{
          width: '20px', height: '20px', borderRadius: '50%', background: '#f0ecff', color: '#4c3fd6',
          fontSize: '11px', fontWeight: 700, display: 'inline-flex', alignItems: 'center',
          justifyContent: 'center', flexShrink: 0,
        }}>
          {index + 1}
        </span>
        <Wrench size={13} color="#6c4bd8" />
        {step.plan_step && (
          <span style={{
            fontSize: '11px', color: '#6c4bd8', background: '#f0ecff', borderRadius: '999px',
            padding: '1px 8px', whiteSpace: 'nowrap',
          }}>
            计划第 {step.plan_step} 步
          </span>
        )}
        <strong style={{ fontSize: '12.5px', color: '#241f4d' }}>{step.tool}</strong>
        {step.ok
          ? <CheckCircle2 size={14} color="#1f8a5f" />
          : <AlertTriangle size={14} color="#c2410c" />}
        <span style={{ marginLeft: 'auto', fontSize: '11.5px', color: '#8d87a8' }}>
          {step.ok ? '成功' : '失败'}
        </span>
      </button>

      {open && (
        <div style={{ marginTop: '8px' }}>
          <div style={{ fontSize: '11.5px', color: '#8d87a8', marginBottom: '2px' }}>传了什么</div>
          <pre style={{
            margin: 0, background: '#fbfaff', border: '1px solid #f1eefb', borderRadius: '8px',
            padding: '8px 10px', fontSize: '11.5px', color: '#4a4566', whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}>
            {pretty(step.arguments)}
          </pre>
          <div style={{ fontSize: '11.5px', color: '#8d87a8', margin: '8px 0 0 0' }}>拿回了什么</div>
          <Observation value={step.observation} />
        </div>
      )}
    </div>
  )
}

export default function AgentPanel({ open, onClose }) {
  const overlayRef = useRef(null)
  const [question, setQuestion] = useState('库里有哪几篇论文？其中哪篇被引最多？')
  const [maxSteps, setMaxSteps] = useState(4)
  const [loading, setLoading] = useState(false)
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')
  const [catalog, setCatalog] = useState(null)
  const [catalogError, setCatalogError] = useState('')

  useEffect(() => {
    if (!open || catalog) return
    apiFetch('/api/tools')
      .then(res => res.json())
      .then(payload => {
        if (payload.error) throw new Error(payload.error)
        setCatalog(payload)
      })
      .catch(err => setCatalogError(err.message || '工具清单加载失败'))
  }, [open, catalog])

  useEffect(() => {
    if (!open) return undefined
    const overlay = overlayRef.current
    if (!overlay) return undefined

    // 面板里 Ctrl/⌘ + 滚轮 / 触控板捏合会缩放整个页面，这里直接拦掉，
    // 面板内部仍可正常滚动（只有带修饰键的滚轮被阻止）。
    const onWheel = (event) => {
      if (event.ctrlKey || event.metaKey) event.preventDefault()
    }
    overlay.addEventListener('wheel', onWheel, { passive: false })
    return () => overlay.removeEventListener('wheel', onWheel)
  }, [open])

  async function run() {
    const text = question.trim()
    if (!text) {
      setError('先写一个科研问题，再让 Agent 自己选工具。')
      return
    }
    setLoading(true)
    setError('')
    setResult({ plan: [], steps: [], answer: '', streaming: true })
    try {
      // SSE 流式接口：先出计划，再逐步出工具调用，最后出答案
      const res = await apiFetch('/api/agent/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
        body: JSON.stringify({ question: text, max_steps: maxSteps }),
      })
      if (!res.ok || !res.body) {
        const payload = await res.json().catch(() => ({}))
        throw new Error(payload.detail || 'Agent 执行失败')
      }

      await readSse(res, (event) => {
        if (event.type === 'plan') {
          setResult(prev => ({ ...(prev || {}), plan: event.plan || [], steps: prev?.steps || [], streaming: true }))
        } else if (event.type === 'step') {
          setResult(prev => ({
            ...(prev || {}),
            steps: [...(prev?.steps || []), event.step],
            streaming: true,
          }))
        } else if (event.type === 'final') {
          setResult({ ...(event.result || {}), streaming: false })
        } else if (event.type === 'error') {
          setError(event.detail || 'Agent 执行失败')
        }
      })
    } catch (err) {
      setError(err.message || 'Agent 执行失败')
    } finally {
      setLoading(false)
      setResult(prev => (prev ? { ...prev, streaming: false } : prev))
    }
  }

  if (!open) return null

  return (
    <div
      ref={overlayRef}
      style={{
        position: 'fixed', inset: 0, background: 'rgba(24, 20, 60, 0.45)', zIndex: 99994,
        display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '24px',
        overflowY: 'auto', overscrollBehavior: 'contain',
      }}
    >
      <div style={{
        background: '#fff', width: 'min(1080px, 96vw)', height: '90vh', borderRadius: '16px',
        boxShadow: '0 24px 60px rgba(20, 16, 60, 0.25)', display: 'flex', flexDirection: 'column',
        overflow: 'hidden', flexShrink: 0,
      }}>
        <header style={{
          display: 'flex', alignItems: 'center', gap: '12px', padding: '14px 18px',
          borderBottom: '1px solid #eceaf8', flexShrink: 0,
        }}>
          <Bot size={20} style={{ color: '#6c4bd8' }} />
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: '12px', color: '#7c6cff', fontWeight: 600 }}>自动助手</div>
            <div style={{ fontSize: '16px', fontWeight: 700, color: '#241f4d' }}>
              自动挑工具干活 · 每一步都能点开看
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            style={{
              border: 'none', background: '#f4f2ff', borderRadius: '10px', width: '34px',
              height: '34px', cursor: 'pointer', display: 'flex', alignItems: 'center',
              justifyContent: 'center', color: '#4c3fd6',
            }}
          >
            <X size={18} />
          </button>
        </header>

        <div style={{ display: 'flex', flex: 1, minHeight: 0 }}>
          <div style={{ flex: 1, minWidth: 0, padding: '16px 18px', overflowY: 'auto', background: '#fbfaff' }}>
            <div style={{ fontSize: '12.5px', color: '#5b5478', marginBottom: '6px' }}>
              它不会一上来就回答：先决定要不要查资料，查完再决定下一步。
            </div>
            <textarea
              value={question}
              onChange={event => setQuestion(event.target.value)}
              rows={3}
              placeholder="例如：把库里被引最多的那篇论文的核心贡献总结成三句话"
              style={{
                width: '100%', boxSizing: 'border-box', border: '1px solid #e4e0f4', borderRadius: '12px',
                padding: '11px 12px', fontSize: '13px', resize: 'vertical', outline: 'none',
                fontFamily: 'inherit', lineHeight: 1.7,
              }}
            />

            <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginTop: '10px' }}>
              <label style={{ fontSize: '12.5px', color: '#5b5478', display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
                最多试几步
                <select
                  value={maxSteps}
                  onChange={event => setMaxSteps(Number(event.target.value))}
                  style={{ border: '1px solid #e4e0f4', borderRadius: '8px', padding: '5px 8px', fontSize: '12.5px' }}
                >
                  {[2, 4, 6].map(value => <option key={value} value={value}>{value}</option>)}
                </select>
              </label>
              <span style={{ flex: 1 }} />
              <button
                type="button"
                onClick={run}
                disabled={loading}
                style={{
                  border: 'none', background: '#6c4bd8', color: '#fff', borderRadius: '10px',
                  padding: '10px 18px', fontSize: '13px', cursor: loading ? 'default' : 'pointer',
                  display: 'inline-flex', alignItems: 'center', gap: '7px', opacity: loading ? 0.75 : 1,
                }}
              >
                {loading ? <Loader2 size={15} className="spin" /> : <Play size={15} />}
                {loading ? '执行中…' : '让它去做'}
              </button>
            </div>

            {error && (
              <div style={{
                marginTop: '12px', color: '#a12b2b', fontSize: '12.5px', display: 'flex', gap: '6px',
                alignItems: 'center',
              }}>
                <AlertTriangle size={14} /> {error}
              </div>
            )}

            {result && (
              <div style={{ marginTop: '16px', display: 'flex', flexDirection: 'column', gap: '12px' }}>
                <div style={{ border: '1px solid #eceaf8', borderRadius: '12px', padding: '14px 16px', background: '#fff' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '6px' }}>
                    <strong style={{ fontSize: '13px', color: '#241f4d' }}>答案</strong>
                    <span style={{
                      fontSize: '11px', color: '#4c3fd6', background: '#f0ecff', borderRadius: '999px',
                      padding: '2px 8px',
                    }}>
                      {STOP_REASON_TEXT[result.stopped_reason] || result.stopped_reason}
                    </span>
                    <span style={{ fontSize: '11.5px', color: '#8d87a8' }}>{result.model || '本机模型'}</span>
                  </div>
                  <div style={{ fontSize: '13px', color: '#2c274d', lineHeight: 1.85, whiteSpace: 'pre-wrap' }}>
                    {result.answer || (result.streaming ? '正在执行…' : '')}
                  </div>
                  {result.tools_used?.length > 0 && (
                    <div style={{ marginTop: '10px', display: 'flex', gap: '6px', flexWrap: 'wrap' }}>
                      {result.tools_used.map((tool, index) => (
                        <span
                          key={`${tool}-${index}`}
                          style={{
                            fontSize: '11.5px', color: '#5b5478', background: '#f6f4ff',
                            border: '1px solid #ece8fb', borderRadius: '999px', padding: '3px 9px',
                          }}
                        >
                          {tool}
                        </span>
                      ))}
                    </div>
                  )}
                </div>

                {result.plan?.length > 0 && (
                  <div style={{
                    border: '1px solid #eceaf8', borderRadius: '12px', padding: '12px 14px', background: '#fff',
                  }}>
                    <div style={{ fontSize: '12.5px', fontWeight: 700, color: '#241f4d', marginBottom: '6px' }}>
                      先拆成几步（任务计划）
                    </div>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '5px' }}>
                      {result.plan.map((item, index) => (
                        <div
                          key={index}
                          style={{
                            display: 'flex', gap: '8px', alignItems: 'flex-start', fontSize: '12.5px',
                            color: '#4a4566', lineHeight: 1.55,
                          }}
                        >
                          <span style={{
                            color: PLAN_STATUS_COLOR[item.status] || '#8d87a8',
                            fontWeight: 700, flexShrink: 0,
                          }}>
                            {item.status === 'done' ? '✓' : item.status === 'in_progress' ? '●' : item.status === 'failed' ? '✗' : '○'}
                          </span>
                          <span style={{ flex: 1 }}>{index + 1}. {item.task}</span>
                          <span style={{
                            fontSize: '11px', color: PLAN_STATUS_COLOR[item.status] || '#8d87a8',
                            flexShrink: 0,
                          }}>
                            {PLAN_STATUS_TEXT[item.status] || item.status}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                <div>
                  <div style={{ fontSize: '12.5px', fontWeight: 700, color: '#241f4d', marginBottom: '8px' }}>
                    每一步做了什么（{result.steps?.length || 0} 步）
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
                    {(result.steps || []).map((step, index) => (
                      <StepItem key={index} step={step} index={index} />
                    ))}
                    {!result.steps?.length && (
                      <div style={{ fontSize: '12.5px', color: '#8d87a8' }}>
                        这一步没有调用任何工具，模型直接给出了答案。
                      </div>
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>

          <aside style={{
            width: '320px', borderLeft: '1px solid #eceaf8', padding: '16px 16px', overflowY: 'auto',
            background: '#fff',
          }}>
            <div style={{ fontSize: '12.5px', fontWeight: 700, color: '#241f4d', marginBottom: '8px' }}>
              它能用的工具（{catalog?.count ?? '—'}）
            </div>
            {catalogError && <div style={{ fontSize: '12px', color: '#a12b2b' }}>{catalogError}</div>}
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              {(catalog?.tools || []).map(tool => (
                <div key={tool.name} style={{ border: '1px solid #f1eefb', borderRadius: '10px', padding: '9px 11px' }}>
                  <div style={{ fontSize: '12.5px', fontWeight: 600, color: '#3b3459', fontFamily: 'ui-monospace, monospace' }}>
                    {tool.name}
                  </div>
                  <div style={{ fontSize: '11.5px', color: '#6b6488', lineHeight: 1.6, marginTop: '2px' }}>
                    {tool.description}
                  </div>
                  <div style={{ fontSize: '11px', color: '#8d87a8', marginTop: '4px' }}>
                    必填项：{(tool.parameters?.required || []).join('、') || '无'}
                  </div>
                </div>
              ))}
              {!catalog && !catalogError && <div style={{ fontSize: '12px', color: '#8d87a8' }}>加载中…</div>}
            </div>
            <div style={{ marginTop: '12px', fontSize: '11.5px', color: '#8d87a8', lineHeight: 1.7 }}>
              每个工具的参数都有固定格式：乱传参数或漏填必填项会被直接拒绝；执行结果会带上「成功 / 失败」和耗时。
            </div>
          </aside>
        </div>
      </div>
    </div>
  )
}
