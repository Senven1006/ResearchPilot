/**
 * 读取 SSE 响应（fetch + ReadableStream）并逐个事件回调。
 *
 * AgentPanel 与问答共用这一份解析：兼容 `data: {...}\n\n`，
 * 忽略非 data 行与解析失败的事件，避免一个坏事件把整条流打断。
 */
export async function readSse(response, onEvent) {
  if (!response.body) throw new Error('当前浏览器不支持流式读取')

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })

    let cut = buffer.indexOf('\n\n')
    while (cut >= 0) {
      const chunk = buffer.slice(0, cut)
      buffer = buffer.slice(cut + 2)
      for (const line of chunk.split('\n')) {
        if (!line.startsWith('data:')) continue
        try {
          onEvent(JSON.parse(line.slice(5).trim()))
        } catch {
          // 忽略解析失败的单条事件
        }
      }
      cut = buffer.indexOf('\n\n')
    }
  }
}
