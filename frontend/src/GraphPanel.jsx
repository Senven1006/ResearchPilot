import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, ArrowRight, BookOpen, GitBranch, Loader2, RefreshCw, X } from 'lucide-react'
import { apiFetch } from './api'

/**
 * 学术图谱面板：用 Canvas 自己画力导向引用网络（不引入额外图库）。
 *
 * 数据来自 GET /api/graph/summary 的 network 字段：
 *   nodes: {node, label, kind, role, year, in_degree, pagerank, foundational_score, filename, arxiv_id}
 *   edges: {source, target, internal, from_blob}
 *
 * 交互：拖拽画布平移、滚轮缩放、悬停高亮、点击看详情、年份过滤、生成一份综述提纲。
 */

const STATUS_STYLE = {
  solved_candidate: { color: '#1f8a5f', chip: '#e6f6ee', bg: '#f4fbf7' },
  partial: { color: '#a15c00', chip: '#fdf1e3', bg: '#fffaf3' },
  open: { color: '#4c3fd6', chip: '#f0ecff', bg: '#fbfaff' },
}

const STATUS_TEXT = {
  solved_candidate: '存在较强的后续解决证据',
  partial: '发现部分相关后续工作',
  open: '当前文献库未发现解决证据',
}

const ROLE_STYLE = {
  foundational: { color: '#6c4bd8', ring: '#b9a6ff', label: '核心论文（被引最多）' },
  paper: { color: '#2f6feb', ring: '#a9c4ff', label: '你库里的论文' },
  reference: { color: '#b8b2cf', ring: '#e2ddf5', label: '库外被引论文' },
}

const REPULSION = 2600
const SPRING = 0.012
const CENTER_PULL = 0.006
const DAMPING = 0.86

function seedPositions(nodes, width, height) {
  const cx = width / 2
  const cy = height / 2
  const golden = Math.PI * (3 - Math.sqrt(5))
  nodes.forEach((node, index) => {
    const radius = 12 * Math.sqrt(index + 1)
    node.x = cx + Math.cos(index * golden) * radius
    node.y = cy + Math.sin(index * golden) * radius
    node.vx = 0
    node.vy = 0
  })
}

export default function GraphPanel({ open, onClose, onAsk, onOpenPaper }) {
  const canvasRef = useRef(null)
  const overlayRef = useRef(null)
  const wrapRef = useRef(null)
  const stateRef = useRef({ nodes: [], edges: [], view: { scale: 1, tx: 0, ty: 0 }, alpha: 0 })
  const dragRef = useRef(null)

  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [selected, setSelected] = useState(null)
  const [hovered, setHovered] = useState(null)
  const [minYear, setMinYear] = useState(0)
  const [topic, setTopic] = useState('注意力机制与机器翻译')
  const [outline, setOutline] = useState(null)
  const [outlineLoading, setOutlineLoading] = useState(false)
  const [future, setFuture] = useState(null)
  const [futureLoading, setFutureLoading] = useState(false)
  const [futureError, setFutureError] = useState('')

  // 渲染循环里要读的"当前状态"放 ref：避免每次悬停/选中都重启 requestAnimationFrame
  const hoverRef = useRef(null)
  const selectedRef = useRef(null)
  useEffect(() => {
    selectedRef.current = selected
  }, [selected])

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const res = await apiFetch('/api/graph/summary?top_n=12')
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '图谱加载失败')
      setData(payload)
      const years = (payload.network?.nodes || []).map(node => node.year).filter(Boolean)
      setMinYear(years.length ? Math.min(...years) : 0)
    } catch (err) {
      setError(err.message || '图谱加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (!open || data) return undefined
    // 放到下一个任务里再触发请求：避免在 effect 体内同步 setState（react-hooks 规则）
    const timer = window.setTimeout(() => { load() }, 0)
    return () => window.clearTimeout(timer)
  }, [open, data, load])

  const years = useMemo(() => {
    const values = (data?.network?.nodes || []).map(node => node.year).filter(Boolean)
    if (!values.length) return []
    const min = Math.min(...values)
    const max = Math.max(...values)
    return Array.from({ length: max - min + 1 }, (_, index) => min + index)
  }, [data])

  const visible = useMemo(() => {
    const nodes = (data?.network?.nodes || []).filter(node => !node.year || node.year >= minYear)
    const ids = new Set(nodes.map(node => node.node))
    const edges = (data?.network?.edges || []).filter(edge => ids.has(edge.source) && ids.has(edge.target))
    return { nodes, edges }
  }, [data, minYear])

  // 数据变化时重建布局
  useEffect(() => {
    const canvas = canvasRef.current
    if (!open || !canvas || !data) return
    const width = canvas.clientWidth || 900
    const height = canvas.clientHeight || 560

    const nodes = visible.nodes.map(node => ({ ...node }))
    seedPositions(nodes, width, height)
    const maxRank = Math.max(1e-9, ...nodes.map(node => node.pagerank || 0))
    nodes.forEach(node => {
      node.radius = 3.5 + 16 * Math.sqrt((node.pagerank || 0) / maxRank)
    })
    stateRef.current.nodes = nodes
    stateRef.current.edges = visible.edges
    stateRef.current.index = new Map(nodes.map(node => [node.node, node]))
    stateRef.current.view = { scale: 1, tx: 0, ty: 0 }
    stateRef.current.alpha = 1
  }, [open, data, visible])

  // 渲染循环
  useEffect(() => {
    if (!open || !data) return undefined
    const canvas = canvasRef.current
    if (!canvas) return undefined
    const context = canvas.getContext('2d')
    let frame = 0
    let running = true

    const resize = () => {
      const ratio = window.devicePixelRatio || 1
      const width = canvas.clientWidth
      const height = canvas.clientHeight
      canvas.width = Math.max(1, Math.floor(width * ratio))
      canvas.height = Math.max(1, Math.floor(height * ratio))
      context.setTransform(ratio, 0, 0, ratio, 0, 0)
    }
    resize()

    const tick = () => {
      if (!running) return
      const state = stateRef.current
      const { nodes, edges, view } = state
      const width = canvas.clientWidth
      const height = canvas.clientHeight

      if (state.alpha > 0.01) {
        const index = state.index
        const cx = width / 2
        const cy = height / 2

        for (let i = 0; i < nodes.length; i += 1) {
          const a = nodes[i]
          for (let j = i + 1; j < nodes.length; j += 1) {
            const b = nodes[j]
            let dx = a.x - b.x
            let dy = a.y - b.y
            let distance = Math.hypot(dx, dy) || 0.01
            if (distance > 900) continue
            const force = REPULSION / (distance * distance)
            dx /= distance
            dy /= distance
            a.vx += dx * force
            a.vy += dy * force
            b.vx -= dx * force
            b.vy -= dy * force
          }
        }

        for (const edge of edges) {
          const a = index.get(edge.source)
          const b = index.get(edge.target)
          if (!a || !b) continue
          const dx = b.x - a.x
          const dy = b.y - a.y
          const distance = Math.hypot(dx, dy) || 0.01
          const rest = edge.internal ? 70 : 110
          const force = (distance - rest) * SPRING * (edge.internal ? 1.8 : 0.9)
          const ux = (dx / distance) * force
          const uy = (dy / distance) * force
          a.vx += ux
          a.vy += uy
          b.vx -= ux
          b.vy -= uy
        }

        for (const node of nodes) {
          node.vx += (cx - node.x) * CENTER_PULL
          node.vy += (cy - node.y) * CENTER_PULL
          node.vx *= DAMPING
          node.vy *= DAMPING
          node.x += node.vx * state.alpha
          node.y += node.vy * state.alpha
        }
        state.alpha *= 0.985
      }

      context.clearRect(0, 0, width, height)
      context.save()
      context.translate(view.tx, view.ty)
      context.scale(view.scale, view.scale)

      const index = state.index
      const hoveredNode = hoverRef.current
      const selectedNode = selectedRef.current

      for (const edge of edges) {
        const a = index.get(edge.source)
        const b = index.get(edge.target)
        if (!a || !b) continue
        const active = hoveredNode && (hoveredNode.node === a.node || hoveredNode.node === b.node)
        context.strokeStyle = active ? 'rgba(108, 75, 216, 0.55)' : edge.internal ? 'rgba(47, 111, 235, 0.35)' : 'rgba(160, 152, 190, 0.18)'
        context.lineWidth = active ? 1.8 : edge.internal ? 1.1 : 0.7
        context.beginPath()
        context.moveTo(a.x, a.y)
        context.lineTo(b.x, b.y)
        context.stroke()
      }

      for (const node of nodes) {
        const style = ROLE_STYLE[node.role] || ROLE_STYLE.paper
        const isSelected = selectedNode && selectedNode.node === node.node
        const isHovered = hoveredNode && hoveredNode.node === node.node
        context.beginPath()
        context.arc(node.x, node.y, node.radius + (isSelected ? 2.5 : 0), 0, Math.PI * 2)
        context.fillStyle = node.role === 'reference' ? '#cfcae4' : style.color
        context.globalAlpha = node.role === 'reference' ? 0.75 : 1
        context.fill()
        context.globalAlpha = 1
        if (isSelected || isHovered) {
          context.strokeStyle = style.ring
          context.lineWidth = 2
          context.stroke()
        }
      }

      context.textAlign = 'center'
      context.textBaseline = 'top'
      for (const node of nodes) {
        const important = node.role === 'foundational' || (node.kind === 'paper' && (node.in_degree || 0) >= 2)
        if (!important && !(hoveredNode && hoveredNode.node === node.node)) continue
        const label = (node.label || node.node).slice(0, 26)
        context.font = `${node.role === 'foundational' ? '600 11px' : '11px'} "Segoe UI", sans-serif`
        context.fillStyle = node.role === 'foundational' ? '#3b2b8f' : '#4a4566'
        context.fillText(label, node.x, node.y + node.radius + 4)
      }
      context.restore()

      frame = window.requestAnimationFrame(tick)
    }
    frame = window.requestAnimationFrame(tick)

    const onResize = () => {
      resize()
      stateRef.current.alpha = Math.max(stateRef.current.alpha, 0.4)
    }
    window.addEventListener('resize', onResize)
    return () => {
      running = false
      window.cancelAnimationFrame(frame)
      window.removeEventListener('resize', onResize)
    }
  }, [open, data])

  const toWorld = useCallback((event) => {
    const canvas = canvasRef.current
    const rect = canvas.getBoundingClientRect()
    const view = stateRef.current.view
    return {
      x: (event.clientX - rect.left - view.tx) / view.scale,
      y: (event.clientY - rect.top - view.ty) / view.scale,
    }
  }, [])

  const nodeAt = useCallback((point) => {
    const nodes = stateRef.current.nodes
    let found = null
    for (const node of nodes) {
      if (Math.hypot(node.x - point.x, node.y - point.y) <= node.radius + 5) {
        found = node
        break
      }
    }
    return found
  }, [])

  function handleMouseDown(event) {
    const point = toWorld(event)
    const node = nodeAt(point)
    if (node) {
      dragRef.current = { type: 'node', node }
    } else {
      dragRef.current = {
        type: 'pan',
        startX: event.clientX,
        startY: event.clientY,
        originTx: stateRef.current.view.tx,
        originTy: stateRef.current.view.ty,
      }
    }
  }

  function handleMouseMove(event) {
    const drag = dragRef.current
    if (drag?.type === 'pan') {
      stateRef.current.view.tx = drag.originTx + (event.clientX - drag.startX)
      stateRef.current.view.ty = drag.originTy + (event.clientY - drag.startY)
      return
    }
    if (drag?.type === 'node') {
      const point = toWorld(event)
      drag.node.x = point.x
      drag.node.y = point.y
      drag.node.vx = 0
      drag.node.vy = 0
      stateRef.current.alpha = Math.max(stateRef.current.alpha, 0.15)
      return
    }
    const node = nodeAt(toWorld(event))
    hoverRef.current = node ? { node: node.node, data: node } : null
    setHovered(node ? { node: node.node, x: event.clientX, y: event.clientY, data: node } : null)
  }

  function handleMouseUp() {
    dragRef.current = null
  }

  function handleClick(event) {
    const node = nodeAt(toWorld(event))
    setSelected(node ? { ...node } : null)
  }

  // 浏览器的 Ctrl/⌘ + 滚轮会缩放整个页面，面板里必须拦下来：
  // - canvas 上：滚轮 = 图谱缩放（用原生监听器，passive:false 才能 preventDefault；
  //   React 的 onWheel 挂在 passive 监听上，拦不住默认行为）
  // - 面板其余区域：Ctrl/⌘ + 滚轮直接吃掉，避免背后的主页面跟着缩放
  useEffect(() => {
    if (!open) return undefined
    const canvas = canvasRef.current
    const overlay = overlayRef.current
    if (!canvas || !overlay) return undefined

    const onCanvasWheel = (event) => {
      event.preventDefault()
      event.stopPropagation()
      const rect = canvas.getBoundingClientRect()
      const view = stateRef.current.view
      const factor = Math.exp(-event.deltaY * 0.0015)
      const scale = Math.min(3, Math.max(0.35, view.scale * factor))
      const px = event.clientX - rect.left
      const py = event.clientY - rect.top
      view.tx = px - ((px - view.tx) / view.scale) * scale
      view.ty = py - ((py - view.ty) / view.scale) * scale
      view.scale = scale
    }

    const onOverlayWheel = (event) => {
      if (event.ctrlKey || event.metaKey) event.preventDefault()
    }

    canvas.addEventListener('wheel', onCanvasWheel, { passive: false })
    overlay.addEventListener('wheel', onOverlayWheel, { passive: false })
    return () => {
      canvas.removeEventListener('wheel', onCanvasWheel)
      overlay.removeEventListener('wheel', onOverlayWheel)
    }
  }, [open])

  async function extractFutureWork() {
    setFutureLoading(true)
    setFutureError('')
    try {
      const res = await apiFetch('/api/graph/future-work', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filenames: [], use_model: true }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '抽取失败')
      setFuture(payload)
    } catch (err) {
      setFutureError(err.message || '抽取失败')
    } finally {
      setFutureLoading(false)
    }
  }

  async function makeOutline() {
    setOutlineLoading(true)
    setError('')
    try {
      const res = await apiFetch('/api/graph/review', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ topic, top_k: 6 }),
      })
      const payload = await res.json()
      if (!res.ok) throw new Error(payload.detail || '综述生成失败')
      setOutline(payload)
    } catch (err) {
      setError(err.message || '综述生成失败')
    } finally {
      setOutlineLoading(false)
    }
  }

  if (!open) return null

  const stats = data?.stats || {}
  const foundational = data?.foundational || []
  const hasGraph = (data?.network?.nodes?.length || 0) > 0

  return (
    <div
      ref={overlayRef}
      style={{
        position: 'fixed', inset: 0, background: 'rgba(24, 20, 60, 0.45)', zIndex: 99993,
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
          <GitBranch size={19} style={{ color: '#6c4bd8' }} />
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: '12px', color: '#7c6cff', fontWeight: 600 }}>引用关系图</div>
            <div style={{ fontSize: '16px', fontWeight: 700, color: '#241f4d' }}>
              论文谁引用了谁 · 哪几篇最关键 · 研究怎么一步步演进
            </div>
          </div>
          <button
            type="button"
            onClick={load}
            title="重新计算图谱"
            style={{
              border: 'none', background: '#f4f2ff', borderRadius: '10px', width: '34px',
              height: '34px', cursor: 'pointer', display: 'flex', alignItems: 'center',
              justifyContent: 'center', color: '#4c3fd6',
            }}
          >
            <RefreshCw size={16} />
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
          <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', background: '#fbfaff' }}>
            <div style={{
              display: 'flex', alignItems: 'center', gap: '10px', flexWrap: 'wrap',
              padding: '10px 16px', borderBottom: '1px solid #eceaf8', fontSize: '12.5px', color: '#5b5478',
            }}>
              {loading ? (
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
                  <Loader2 size={14} className="spin" /> 正在算谁更关键…
                </span>
              ) : (
                <>
                  <span>论文 <strong>{stats.papers ?? 0}</strong> 篇</span>
                  <span>引用关系 <strong>{stats.edges ?? 0}</strong> 条</span>
                  <span>库里互相引用 <strong>{stats.internal_edges ?? 0}</strong> 条</span>
                  <span>常被一起提到 <strong>{stats.strong_co_citation_pairs ?? 0}</strong> 对</span>
                  <span style={{ flex: 1 }} />
                  {years.length > 0 && (
                    <label style={{ display: 'inline-flex', alignItems: 'center', gap: '8px' }}>
                      年份 ≥
                      <input
                        type="range"
                        min={years[0]}
                        max={years[years.length - 1]}
                        value={minYear || years[0]}
                        onChange={event => setMinYear(Number(event.target.value))}
                        style={{ width: '130px' }}
                      />
                      <strong>{minYear || years[0]}</strong>
                    </label>
                  )}
                </>
              )}
            </div>

            <div ref={wrapRef} style={{ position: 'relative', flex: 1, minHeight: 0 }}>
              <canvas
                ref={canvasRef}
                style={{ width: '100%', height: '100%', display: 'block', cursor: hovered ? 'pointer' : 'grab' }}
                onMouseDown={handleMouseDown}
                onMouseMove={handleMouseMove}
                onMouseUp={handleMouseUp}
                onMouseLeave={() => { dragRef.current = null; hoverRef.current = null; setHovered(null) }}
                onClick={handleClick}
              />
              {!hasGraph && !loading && (
                <div style={{
                  position: 'absolute', inset: 0, display: 'flex', alignItems: 'center',
                  justifyContent: 'center', flexDirection: 'column', gap: '8px', color: '#8d87a8',
                  fontSize: '13px', textAlign: 'center', padding: '24px',
                }}>
                  <GitBranch size={26} />
                  还没有可建图的论文。先上传并解析几篇带参考文献的论文，图谱会自动生成。
                </div>
              )}
              <div style={{
                position: 'absolute', left: '14px', bottom: '12px', display: 'flex', gap: '14px',
                background: 'rgba(255,255,255,0.86)', border: '1px solid #eceaf8', borderRadius: '10px',
                padding: '7px 12px', fontSize: '11.5px', color: '#5b5478',
              }}>
                {Object.entries(ROLE_STYLE).map(([role, style]) => (
                  <span key={role} style={{ display: 'inline-flex', alignItems: 'center', gap: '5px' }}>
                    <i style={{ width: '9px', height: '9px', borderRadius: '50%', background: style.color, display: 'inline-block' }} />
                    {style.label}
                  </span>
                ))}
                <span style={{ color: '#9b95b5' }}>圆点越大 = 这篇越关键</span>
              </div>
            </div>
          </div>

          <aside style={{
            width: '330px', borderLeft: '1px solid #eceaf8', display: 'flex', flexDirection: 'column',
            overflowY: 'auto', padding: '14px 16px', gap: '12px', background: '#fff',
          }}>
            {error && (
              <div style={{ color: '#a12b2b', fontSize: '12.5px', display: 'flex', gap: '6px' }}>
                <AlertTriangle size={14} /> {error}
              </div>
            )}

            {selected ? (
              <div style={{ border: '1px solid #eceaf8', borderRadius: '12px', padding: '12px 14px' }}>
                <div style={{ fontSize: '11.5px', color: '#7c6cff', fontWeight: 600 }}>
                  {ROLE_STYLE[selected.role]?.label || '节点'}
                </div>
                <div style={{ fontSize: '14px', fontWeight: 700, color: '#241f4d', lineHeight: 1.45, marginTop: '2px' }}>
                  {selected.label}
                </div>
                <div style={{ marginTop: '8px', fontSize: '12.5px', color: '#5b5478', lineHeight: 1.9 }}>
                  <div>被引用 <strong>{selected.in_degree ?? 0}</strong> 次 · 关键度 <strong>{(selected.pagerank ?? 0).toFixed(2)}</strong></div>
                  <div>核心程度 <strong>{(selected.foundational_score ?? 0).toFixed(2)}</strong>{selected.year ? ` · ${selected.year} 年` : ''}</div>
                  {selected.arxiv_id && <div>arXiv <strong>{selected.arxiv_id}</strong></div>}
                </div>
                <div style={{ display: 'flex', gap: '8px', marginTop: '10px', flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    onClick={() => onAsk?.(selected.label)}
                    style={{
                      border: 'none', background: '#f0ecff', color: '#4c3fd6', borderRadius: '9px',
                      padding: '7px 11px', fontSize: '12.5px', cursor: 'pointer',
                      display: 'inline-flex', alignItems: 'center', gap: '5px',
                    }}
                  >
                    针对这篇提问 <ArrowRight size={13} />
                  </button>
                  {selected.filename && (
                    <button
                      type="button"
                      onClick={() => onOpenPaper?.(selected.filename)}
                      style={{
                        border: '1px solid #eceaf8', background: '#fff', color: '#4a4566',
                        borderRadius: '9px', padding: '7px 11px', fontSize: '12.5px', cursor: 'pointer',
                        display: 'inline-flex', alignItems: 'center', gap: '5px',
                      }}
                    >
                      <BookOpen size={13} /> 在阅读器打开
                    </button>
                  )}
                </div>
              </div>
            ) : (
              <div style={{ fontSize: '12.5px', color: '#8d87a8', lineHeight: 1.8 }}>
                点任意一个圆点，就能看它被引用了多少次、有多关键；圆点越大，说明这篇论文在图里越核心。
              </div>
            )}

            <div style={{ borderTop: '1px solid #f1eefb', paddingTop: '12px' }}>
              <div style={{ fontSize: '12.5px', fontWeight: 700, color: '#241f4d', marginBottom: '8px' }}>
                核心论文 Top {foundational.length}
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                {foundational.slice(0, 6).map((item, index) => (
                  <button
                    key={item.node}
                    type="button"
                    onClick={() => {
                      const node = stateRef.current.index?.get(item.node)
                      setSelected(node ? { ...node } : item)
                    }}
                    style={{
                      textAlign: 'left', border: '1px solid #f1eefb', background: '#fbfaff',
                      borderRadius: '9px', padding: '7px 10px', cursor: 'pointer', fontSize: '12px',
                      color: '#3b3459', lineHeight: 1.5,
                    }}
                  >
                    <span style={{ color: '#7c6cff', fontWeight: 700, marginRight: '6px' }}>{index + 1}</span>
                    {item.label.slice(0, 52)}
                    <span style={{ color: '#8d87a8' }}> · 被引 {item.in_degree}</span>
                  </button>
                ))}
                {!foundational.length && <span style={{ fontSize: '12px', color: '#8d87a8' }}>还没有可排序的核心论文。</span>}
              </div>
            </div>

            <div style={{ borderTop: '1px solid #f1eefb', paddingTop: '12px' }}>
              <div style={{ fontSize: '12.5px', fontWeight: 700, color: '#241f4d', marginBottom: '8px' }}>
                生成一份综述提纲
              </div>
              <input
                value={topic}
                onChange={event => setTopic(event.target.value)}
                placeholder="综述主题，如 注意力机制与机器翻译"
                style={{
                  width: '100%', boxSizing: 'border-box', border: '1px solid #e4e0f4',
                  borderRadius: '9px', padding: '8px 10px', fontSize: '12.5px', outline: 'none',
                }}
              />
              <button
                type="button"
                onClick={makeOutline}
                disabled={outlineLoading}
                style={{
                  marginTop: '8px', width: '100%', border: 'none', background: '#6c4bd8',
                  color: '#fff', borderRadius: '9px', padding: '9px', fontSize: '13px',
                  cursor: outlineLoading ? 'default' : 'pointer', opacity: outlineLoading ? 0.7 : 1,
                }}
              >
                {outlineLoading ? '生成中…' : '生成综述提纲'}
              </button>

              {outline && (
                <div style={{ marginTop: '10px', display: 'flex', flexDirection: 'column', gap: '10px' }}>
                  {outline.sections?.map(section => (
                    <div key={section.heading}>
                      <div style={{ fontSize: '12px', fontWeight: 700, color: '#4c3fd6', marginBottom: '4px' }}>
                        {section.heading}
                      </div>
                      <ul style={{ margin: 0, paddingLeft: '16px', fontSize: '12px', color: '#4a4566', lineHeight: 1.7 }}>
                        {(section.items || []).slice(0, 4).map((item, index) => (
                          <li key={index}>
                            {item.label || item.title || item.citing
                              ? `${item.label || item.title || item.citing}${item.cited ? ` → ${item.cited}` : ''}`
                              : item.paper}
                          </li>
                        ))}
                      </ul>
                    </div>
                  ))}
                  <div style={{ fontSize: '11.5px', color: '#8d87a8' }}>{outline.note}</div>
                </div>
              )}
            </div>

            <div style={{ borderTop: '1px solid #f1eefb', paddingTop: '12px' }}>
              <div style={{ fontSize: '12.5px', fontWeight: 700, color: '#241f4d', marginBottom: '6px' }}>
                论文自己说的「以后要做什么」
              </div>
              <div style={{ fontSize: '11.5px', color: '#8d87a8', lineHeight: 1.6, marginBottom: '8px' }}>
                从论文的「未来工作 / 结论」里抽出想做的事（每句都能在原文里逐字找到），再看后来入库的论文有没有相关后续工作。
              </div>
              <button
                type="button"
                onClick={extractFutureWork}
                disabled={futureLoading}
                style={{
                  width: '100%', border: '1px solid #d9cfff', background: '#f7f4ff', color: '#4c3fd6',
                  borderRadius: '9px', padding: '9px', fontSize: '12.5px', cursor: futureLoading ? 'default' : 'pointer',
                  opacity: futureLoading ? 0.7 : 1,
                }}
              >
                {futureLoading ? '正在找…' : '看看还有哪些没做'}
              </button>

              {futureError && (
                <div style={{ marginTop: '8px', fontSize: '11.5px', color: '#a12b2b' }}>{futureError}</div>
              )}

              {future && (
                <div style={{ marginTop: '10px', display: 'flex', flexDirection: 'column', gap: '8px' }}>
                  <div style={{ fontSize: '11.5px', color: '#8d87a8' }}>
                    共 {future.count} 条 · 提取方式：{future.method === 'llm+verbatim-check' ? '模型归纳（引文逐字核对）' : '按规则抽取（模型不可用时回退）'}
                  </div>
                  {(future.ideas || []).slice(0, 8).map((idea, index) => (
                    <div key={index} style={{
                      border: '1px solid #f1eefb', borderRadius: '10px', padding: '8px 10px',
                      background: STATUS_STYLE[idea.status]?.bg || '#fff',
                    }}>
                      <div style={{ fontSize: '11.5px', lineHeight: 1.55, color: '#3b3459' }}>
                        {idea.idea}
                      </div>
                      <div style={{ marginTop: '4px', display: 'flex', gap: '6px', alignItems: 'center', flexWrap: 'wrap' }}>
                        <span style={{
                          fontSize: '10.5px', fontWeight: 700, borderRadius: '999px', padding: '1px 7px',
                          color: STATUS_STYLE[idea.status]?.color || '#5b5478',
                          background: STATUS_STYLE[idea.status]?.chip || '#f4f2ff',
                        }}>
                          {STATUS_TEXT[idea.status] || idea.status_label}
                        </span>
                        <span style={{ fontSize: '10.5px', color: '#8d87a8' }}>
                          {idea.paper} · p{idea.page || '?'}{idea.mentions > 1 ? ` · ${idea.mentions} 篇都提到` : ''}
                        </span>
                      </div>
                      <div style={{ marginTop: '4px', fontSize: '11px', color: '#6b6488', lineHeight: 1.55 }}>
                        {idea.status_reason}
                      </div>
                    </div>
                  ))}
                  {future.note && <div style={{ fontSize: '11px', color: '#8d87a8' }}>{future.note}</div>}
                </div>
              )}
            </div>
          </aside>
        </div>

        {hovered && (
          <div style={{
            position: 'fixed', left: hovered.x + 14, top: hovered.y + 14, zIndex: 99999,
            background: 'rgba(36, 31, 77, 0.94)', color: '#fff', borderRadius: '8px',
            padding: '7px 10px', fontSize: '12px', maxWidth: '320px', pointerEvents: 'none',
            lineHeight: 1.5,
          }}>
            <div style={{ fontWeight: 600 }}>{hovered.data.label}</div>
            <div style={{ opacity: 0.8 }}>
              被引 {hovered.data.in_degree} 次 · 关键度 {hovered.data.pagerank.toFixed(2)}
              {hovered.data.year ? ` · ${hovered.data.year}` : ''}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
