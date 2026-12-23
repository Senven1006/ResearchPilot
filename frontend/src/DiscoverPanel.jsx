import { useCallback, useEffect, useRef, useState } from 'react'
import {
  AlertTriangle, ArrowDownToLine, ArrowUpToLine, Compass, ExternalLink,
  Loader2, RefreshCw, ThumbsDown, ThumbsUp, X,
} from 'lucide-react'
import { apiFetch } from './api'

/**
 * 论文发现（模块四）：arXiv 追踪 + 相关性推荐 + 引用含金量 + 智能下钻。
 *
 * 三条数据流：
 *   POST /api/feed/refresh  → 拉一批新论文进 SQLite
 *   GET  /api/feed          → 打分（相关性/时效/代码）+ 可解释理由 + 点赞踩
 *   POST /api/papers/drilldown、/papers/drilldown/import、GET /papers/reference-quality
 */

const DEFAULT_CATEGORIES = 'cs.CL, cs.LG'

function ScoreBadge({ score }) {
  return (
    <span style={{
      fontSize: '11.5px', fontWeight: 700, color: '#4c3fd6', background: '#f0ecff',
      borderRadius: '999px', padding: '2px 8px',
    }}>
      {score.toFixed(3)}
    </span>
  )
}

function VoteButtons({ item, onVote }) {
  return (
    <div style={{ display: 'flex', gap: '6px' }}>
      <button
        type="button"
        onClick={() => onVote(item, item.vote === 1 ? 0 : 1)}
        title="感兴趣：下次刷新时同类内容加权"
        style={{
          border: '1px solid ' + (item.vote === 1 ? '#c7b8ff' : '#eceaf8'),
          background: item.vote === 1 ? '#f0ecff' : '#fff',
          color: item.vote === 1 ? '#4c3fd6' : '#7a7396',
          borderRadius: '8px', padding: '4px 8px', cursor: 'pointer',
          display: 'inline-flex', alignItems: 'center', gap: '4px', fontSize: '12px',
        }}
      >
        <ThumbsUp size={13} />
      </button>
      <button
        type="button"
        onClick={() => onVote(item, item.vote === -1 ? 0 : -1)}
        title="不感兴趣：下次刷新时同类内容降权"
        style={{
          border: '1px solid ' + (item.vote === -1 ? '#f3c6c6' : '#eceaf8'),
          background: item.vote === -1 ? '#fdf0f0' : '#fff',
          color: item.vote === -1 ? '#b03a3a' : '#7a7396',
          borderRadius: '8px', padding: '4px 8px', cursor: 'pointer',
          display: 'inline-flex', alignItems: 'center', gap: '4px', fontSize: '12px',
        }}
      >
        <ThumbsDown size={13} />
      </button>
    </div>
  )
}

function FeedCard({ item, onVote }) {
  const [expanded, setExpanded] = useState(false)
  const date = (item.published || '').slice(0, 10)
  return (
    <div style={{
      border: '1px solid #f1eefb', borderRadius: '12px', padding: '12px 14px', background: '#fff',
    }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: '10px' }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontSize: '13.5px', fontWeight: 600, color: '#241f4d', lineHeight: 1.5 }}>
            {item.title}
          </div>
          <div style={{ fontSize: '11.5px', color: '#8d87a8', marginTop: '3px' }}>
            {date} · {item.authors || '作者未知'} · arXiv:{item.arxiv_id}
          </div>
        </div>
        <ScoreBadge score={item.score} />
      </div>

      <div style={{
        marginTop: '8px', fontSize: '12px', color: '#5b5478', background: '#faf9ff',
        border: '1px solid #f1eefb', borderRadius: '9px', padding: '7px 10px', lineHeight: 1.6,
      }}>
        {item.reason}
      </div>

      {expanded && (
        <div style={{ marginTop: '8px', fontSize: '12px', color: '#4a4566', lineHeight: 1.75 }}>
          {item.abstract}
        </div>
      )}

      <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginTop: '9px' }}>
        <button
          type="button"
          onClick={() => setExpanded(!expanded)}
          style={{
            border: 'none', background: 'transparent', color: '#6c4bd8', fontSize: '12px',
            cursor: 'pointer', padding: 0,
          }}
        >
          {expanded ? '收起摘要' : '展开摘要'}
        </button>
        {item.has_code && (
          <a
            href={item.github_url || '#'}
            target="_blank"
            rel="noreferrer"
            style={{ fontSize: '12px', color: '#1f8a5f', display: 'inline-flex', gap: '3px', alignItems: 'center' }}
          >
            <ArrowUpToLine size={12} /> {
              item.github_status === 'verified'
                ? `开源代码（已验证可访问${item.github_stars ? ` ★${item.github_stars}` : ''}）`
                : item.github_status === 'not_found'
                  ? '有 GitHub 地址（仓库不存在）'
                  : '检测到开源地址（未核实）'
            }
          </a>
        )}
        <a
          href={`https://arxiv.org/abs/${item.arxiv_id}`}
          target="_blank"
          rel="noreferrer"
          style={{ fontSize: '12px', color: '#8d87a8', display: 'inline-flex', gap: '3px', alignItems: 'center' }}
        >
          <ExternalLink size={12} /> arXiv
        </a>
        <span style={{ flex: 1 }} />
        <VoteButtons item={item} onVote={onVote} />
      </div>
    </div>
  )
}

export default function DiscoverPanel({ open, onClose }) {
  const [categories, setCategories] = useState(DEFAULT_CATEGORIES)
  const [query, setQuery] = useState('')
  const [refreshing, setRefreshing] = useState(false)
  const [loading, setLoading] = useState(false)
  const [feed, setFeed] = useState(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  const [papers, setPapers] = useState([])
  const [filename, setFilename] = useState('')
  const [maxRefs, setMaxRefs] = useState(5)
  const [quality, setQuality] = useState(null)
  const [drill, setDrill] = useState(null)
  const [busy, setBusy] = useState('')
  const overlayRef = useRef(null)

  // 面板内 Ctrl/⌘ + 滚轮不要缩放背后的主页面
  useEffect(() => {
    if (!open) return undefined
    const overlay = overlayRef.current
    if (!overlay) return undefined
    const onWheel = (event) => {
      if (event.ctrlKey || event.metaKey) event.preventDefault()
    }
    overlay.addEventListener('wheel', onWheel, { passive: false })
    return () => overlay.removeEventListener('wheel', onWheel)
  }, [open])

  const loadFeed = useCallback(async () => {
    setLoading(true)
    try {
      const res = await apiFetch('/api/feed?limit=30')
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '加载失败')
      setFeed(payload)
    } catch (err) {
      setError(err.message || '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  const loadPapers = useCallback(async () => {
    try {
      const res = await apiFetch('/api/papers/status')
      const payload = await res.json()
      const files = (payload.files || [])
        .map(item => (typeof item === 'string' ? item : item?.filename))
        .filter(Boolean)
      setPapers(files)
      if (files.length && !filename) setFilename(files[0])
    } catch {
      /* 论文库状态拿不到不影响 feed */
    }
  }, [filename])

  useEffect(() => {
    if (!open) return undefined
    // 放到下一个任务里触发请求：避免在 effect 体内同步 setState（react-hooks 规则）
    const timer = window.setTimeout(() => {
      if (!feed) loadFeed()
      if (!papers.length) loadPapers()
    }, 0)
    return () => window.clearTimeout(timer)
  }, [open, feed, papers.length, loadFeed, loadPapers])

  async function refresh() {
    setRefreshing(true)
    setError('')
    setNotice('')
    try {
      const categoryList = categories.split(/[,，\s]+/).map(item => item.trim()).filter(Boolean)
      const res = await apiFetch('/api/feed/refresh', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          categories: categoryList.length ? categoryList : ['cs.CL'],
          query: query.trim(),
          max_results: 40,
        }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '拉取失败')
      setNotice(`本次抓到 ${payload.fetched} 篇，库内累计 ${payload.stats.items} 篇`)
      await loadFeed()
    } catch (err) {
      setError(`${err.message}（联网失败时保留上次结果，稍后重试即可）`)
    } finally {
      setRefreshing(false)
    }
  }

  async function vote(item, value) {
    try {
      const res = await apiFetch(`/api/feed/${item.arxiv_id}/vote`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ vote: value }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '操作失败')
      setFeed(prev => prev && ({
        ...prev,
        items: prev.items.map(entry => (
          entry.arxiv_id === item.arxiv_id ? { ...entry, vote: value } : entry
        )),
      }))
      setNotice(`已记录：${value > 0 ? '感兴趣' : value < 0 ? '不感兴趣' : '取消'}`)
    } catch (err) {
      setError(err.message || '操作失败')
    }
  }

  async function checkQuality() {
    if (!filename) return
    setBusy('quality')
    setError('')
    try {
      const res = await apiFetch(`/api/papers/reference-quality?filename=${encodeURIComponent(filename)}`)
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '读取失败')
      setQuality(payload)
    } catch (err) {
      setError(err.message || '读取失败')
    } finally {
      setBusy('')
    }
  }

  async function startDrill() {
    if (!filename) return
    setBusy('drill')
    setError('')
    try {
      const res = await apiFetch('/api/papers/drilldown', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename, max_refs: maxRefs }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '检索失败')
      setDrill(payload)
    } catch (err) {
      setError(err.message || '检索失败')
    } finally {
      setBusy('')
    }
  }

  async function importPaper(arxivId) {
    setBusy(arxivId)
    setError('')
    try {
      const res = await apiFetch('/api/papers/drilldown/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ arxiv_id: arxivId }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '下载失败')
      setNotice(`已入库 ${payload.filename}（${payload.indexed?.page_count ?? '?'} 页）`)
      await loadPapers()
    } catch (err) {
      setError(err.message || '下载失败')
    } finally {
      setBusy('')
    }
  }

  if (!open) return null

  return (
    <div
      ref={overlayRef}
      style={{
        position: 'fixed', inset: 0, background: 'rgba(24, 20, 60, 0.45)', zIndex: 99995,
        display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '24px',
        overflowY: 'auto', overscrollBehavior: 'contain',
      }}
    >
      <div style={{
        background: '#fff', width: 'min(1180px, 97vw)', height: '90vh', borderRadius: '16px',
        boxShadow: '0 24px 60px rgba(20, 16, 60, 0.25)', display: 'flex', flexDirection: 'column',
        overflow: 'hidden', flexShrink: 0,
      }}>
        <header style={{
          display: 'flex', alignItems: 'center', gap: '12px', padding: '14px 18px',
          borderBottom: '1px solid #eceaf8', flexShrink: 0,
        }}>
          <Compass size={20} style={{ color: '#6c4bd8' }} />
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: '12px', color: '#7c6cff', fontWeight: 600 }}>找新论文</div>
            <div style={{ fontSize: '16px', fontWeight: 700, color: '#241f4d' }}>
              追新论文 · 按你的库推荐 · 引用是不是真用了 · 顺着参考文献找原文
            </div>
          </div>
          <button
            type="button"
            onClick={refresh}
            disabled={refreshing}
            style={{
              border: 'none', background: '#6c4bd8', color: '#fff', borderRadius: '10px',
              padding: '8px 13px', fontSize: '12.5px', cursor: refreshing ? 'default' : 'pointer',
              display: 'inline-flex', alignItems: 'center', gap: '6px', opacity: refreshing ? 0.75 : 1,
            }}
          >
            {refreshing ? <Loader2 size={14} className="spin" /> : <RefreshCw size={14} />}
            {refreshing ? '拉取中…' : '拉取最新论文'}
          </button>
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
          <section style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', background: '#fbfaff' }}>
            <div style={{
              display: 'flex', gap: '8px', alignItems: 'center', padding: '10px 16px',
              borderBottom: '1px solid #eceaf8', fontSize: '12.5px', flexWrap: 'wrap',
            }}>
              <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', color: '#5b5478' }}>
                方向
                <input
                  value={categories}
                  onChange={event => setCategories(event.target.value)}
                  placeholder="cs.CL, cs.LG"
                  style={{
                    border: '1px solid #e4e0f4', borderRadius: '8px', padding: '5px 8px',
                    fontSize: '12px', width: '140px',
                  }}
                />
              </label>
              <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', color: '#5b5478' }}>
                关键词
                <input
                  value={query}
                  onChange={event => setQuery(event.target.value)}
                  placeholder="留空按分类抓（可选）"
                  style={{
                    border: '1px solid #e4e0f4', borderRadius: '8px', padding: '5px 8px',
                    fontSize: '12px', width: '170px',
                  }}
                />
              </label>
              <span style={{ flex: 1 }} />
              {feed?.stats && (
                <span style={{ color: '#8d87a8' }}>
                  已收 {feed.stats.items} 篇 · 赞 {feed.stats.upvotes} · 踩 {feed.stats.downvotes}
                  {feed.auto_refresh?.enabled
                    ? ` · 自动追踪：每 ${feed.auto_refresh.hours} 小时`
                    : ' · 自动追踪：已关闭'}
                </span>
              )}
            </div>

            {error && (
              <div style={{
                margin: '10px 16px 0', color: '#a12b2b', fontSize: '12.5px',
                display: 'flex', gap: '6px', alignItems: 'flex-start',
              }}>
                <AlertTriangle size={14} style={{ marginTop: '2px' }} /> {error}
              </div>
            )}
            {notice && (
              <div style={{ margin: '10px 16px 0', color: '#1f8a5f', fontSize: '12.5px' }}>{notice}</div>
            )}

            <div style={{ flex: 1, overflowY: 'auto', padding: '12px 16px', display: 'flex', flexDirection: 'column', gap: '10px' }}>
              {loading && <div style={{ fontSize: '12.5px', color: '#8d87a8' }}>加载中…</div>}
              {!loading && feed && feed.items.length === 0 && (
                <div style={{
                  fontSize: '12.5px', color: '#8d87a8', lineHeight: 1.8,
                  border: '1px dashed #e4e0f4', borderRadius: '12px', padding: '18px',
                }}>
                  还没有推荐。点右上角「拉取最新论文」从 arXiv 拿一批（需要外网）；
                  拿到后会按「像不像你库里的方向 + 新不新 + 有没有开源代码」排好序。
                </div>
              )}
              {(feed?.items || []).map(item => (
                <FeedCard key={item.arxiv_id} item={item} onVote={vote} />
              ))}
            </div>
          </section>

          <aside style={{
            width: '360px', borderLeft: '1px solid #eceaf8', padding: '14px 16px',
            overflowY: 'auto', background: '#fff',
          }}>
            <div style={{ fontSize: '12.5px', fontWeight: 700, color: '#241f4d', marginBottom: '6px' }}>
              顺着参考文献找原文
            </div>
            <div style={{ fontSize: '11.5px', color: '#8d87a8', lineHeight: 1.7, marginBottom: '8px' }}>
              选一篇你库里的论文，按它引用的文献标题去 arXiv 找原文；相似度够高才算找到，你确认后才会下载入库。
            </div>

            <select
              value={filename}
              onChange={event => setFilename(event.target.value)}
              style={{
                width: '100%', border: '1px solid #e4e0f4', borderRadius: '9px',
                padding: '7px 9px', fontSize: '12px', background: '#fff',
              }}
            >
              {papers.length === 0 && <option value="">（论文库为空）</option>}
              {papers.map(name => <option key={name} value={name}>{name}</option>)}
            </select>

            <div style={{ display: 'flex', gap: '8px', marginTop: '8px', alignItems: 'center' }}>
              <label style={{ fontSize: '12px', color: '#5b5478', display: 'inline-flex', alignItems: 'center', gap: '5px' }}>
                找几条
                <select
                  value={maxRefs}
                  onChange={event => setMaxRefs(Number(event.target.value))}
                  style={{ border: '1px solid #e4e0f4', borderRadius: '7px', padding: '3px 6px', fontSize: '12px' }}
                >
                  {[3, 5, 8].map(value => <option key={value} value={value}>{value}</option>)}
                </select>
              </label>
              <span style={{ flex: 1 }} />
              <button
                type="button"
                onClick={checkQuality}
                disabled={busy === 'quality' || !filename}
                style={{
                  border: '1px solid #eceaf8', background: '#fff', color: '#4a4566',
                  borderRadius: '9px', padding: '6px 10px', fontSize: '12px', cursor: 'pointer',
                }}
              >
                {busy === 'quality' ? '统计中…' : '看引用质量'}
              </button>
              <button
                type="button"
                onClick={startDrill}
                disabled={busy === 'drill' || !filename}
                style={{
                  border: 'none', background: '#6c4bd8', color: '#fff', borderRadius: '9px',
                  padding: '6px 10px', fontSize: '12px', cursor: 'pointer',
                  display: 'inline-flex', alignItems: 'center', gap: '5px',
                }}
              >
                {busy === 'drill' ? <Loader2 size={13} className="spin" /> : <ArrowDownToLine size={13} />}
                找原文
              </button>
            </div>

            {quality && (
              <div style={{ marginTop: '12px', border: '1px solid #f1eefb', borderRadius: '10px', padding: '10px 11px' }}>
                <div style={{ fontSize: '12px', color: '#241f4d', fontWeight: 600, marginBottom: '5px' }}>
                  引用质量（共 {quality.reference_count} 条）
                </div>
                <div style={{ fontSize: '11.5px', color: '#5b5478', lineHeight: 1.8 }}>
                  真用了 {quality.counts.core} · 一般 {quality.counts.normal} ·
                  可能是凑数 {quality.counts.perfunctory} · 正文没提 {quality.counts.uncited}
                </div>
                <div style={{ marginTop: '6px', display: 'flex', flexDirection: 'column', gap: '4px' }}>
                  {(quality.items || []).filter(item => item.level === 'core').slice(0, 4).map(item => (
                    <div key={item.number} style={{ fontSize: '11.5px', color: '#4a4566' }}>
                      [{item.number}] {item.label.slice(0, 60)}
                    </div>
                  ))}
                </div>
              </div>
            )}

            {drill && (
              <div style={{ marginTop: '12px', display: 'flex', flexDirection: 'column', gap: '8px' }}>
                <div style={{ fontSize: '12px', color: '#241f4d', fontWeight: 600 }}>
                  参考文献原文（相似度门槛 {drill.threshold}）
                </div>
                {(drill.results || []).map(item => {
                  const candidates = item.best ? [item.best] : item.candidates || []
                  return (
                    <div key={`${item.number}-${item.title}`} style={{
                      border: '1px solid #f1eefb', borderRadius: '10px', padding: '9px 10px',
                    }}>
                      <div style={{ fontSize: '11.5px', color: '#3b3459', lineHeight: 1.55 }}>
                        [{item.number}] {item.title.slice(0, 70)}
                      </div>
                      <div style={{ marginTop: '4px', fontSize: '11.5px' }}>
                        {item.status === 'matched' && <span style={{ color: '#1f8a5f' }}>找到了 · 相似度 {candidates[0]?.similarity}</span>}
                        {item.status === 'known' && <span style={{ color: '#4c3fd6' }}>这条已有 arXiv 编号</span>}
                        {item.status === 'not_found' && <span style={{ color: '#a15c00' }}>没找到：{item.reason}</span>}
                      </div>
                      {candidates.length > 0 && (
                        <div style={{ display: 'flex', gap: '6px', marginTop: '6px', alignItems: 'center' }}>
                          <span style={{ fontSize: '11px', color: '#8d87a8', flex: 1, overflow: 'hidden', textOverflow: 'ellipsis' }}>
                            {candidates[0].title.slice(0, 46)}
                          </span>
                          <button
                            type="button"
                            onClick={() => importPaper(candidates[0].arxiv_id)}
                            disabled={busy === candidates[0].arxiv_id}
                            style={{
                              border: 'none', background: '#f0ecff', color: '#4c3fd6',
                              borderRadius: '8px', padding: '4px 9px', fontSize: '11.5px',
                              cursor: 'pointer',
                            }}
                          >
                            {busy === candidates[0].arxiv_id ? '下载中…' : '下载并入库'}
                          </button>
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            )}
          </aside>
        </div>
      </div>
    </div>
  )
}
