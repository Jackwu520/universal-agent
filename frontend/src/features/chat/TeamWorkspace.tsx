import { useState, useEffect, useId, useRef, useCallback, useLayoutEffect } from 'react'
import { createPortal } from 'react-dom'
import { confirmRemove } from '../../shared/confirm'
import { useClickOutside, useEscape } from '../../shared/useDismiss'
import { Robot } from '../../avatar/Robot'
import { Icon } from '../../shared/Icon'
import { api, errorText } from '../../core/api/client'
import type { SessionMeta, AgentCard } from '../../core/contracts/types'
import type { NewSessionInput } from './NewSessionDialog'
import { MemberIcon } from './MemberIcon'
import './team.css'

const presetKey = 'ua.team.presets.v1'
export type Team = Pick<NewSessionInput,'title'|'participants'|'routing'|'turnBudget'|'modelId'>
export function readTeams(): Team[] {
  try {
    const data = JSON.parse(localStorage.getItem(presetKey) || '[]')
    return Array.isArray(data) ? data.filter(t => typeof t?.title === 'string' &&
      Array.isArray(t.participants) && t.participants.every((p: {agent_id?:string}) => typeof p?.agent_id === 'string')) : []
  } catch { return [] }
}
export function saveTeam({title, participants, routing, turnBudget, modelId}: Team, previous?: string) {
  const stored=readTeams()
  if(previous && previous!==title && stored.some(t=>t.title===title)){
    throw new Error('该团队名称已存在，请换一个名称')
  }
  const others=stored.filter(t=>t.title!==(previous ?? title))
  localStorage.setItem(presetKey, JSON.stringify([{title,participants,routing,turnBudget,modelId:modelId ?? null},...others]))
}
interface Props {
  agents: AgentCard[]
  sessions: SessionMeta[]
  onSelect: (id:string)=>void
  onRemove: (id:string)=>void
  onNew: (team?: Team, edit?: boolean)=>void
  onManage: ()=>void
  onToggle: ()=>void
  onExpand: ()=>void
  monitoring: boolean
}

export function TeamHome({agents,sessions,onSelect,onRemove,onNew,onManage,onToggle,onExpand,monitoring}:Props) {
  const [recentMenu, setRecentMenu] = useState<{ sessionId: string; x: number; y: number } | null>(null)
  const recentMenuRef = useRef<HTMLDivElement | null>(null)
  const recentTriggerRef = useRef<HTMLButtonElement | null>(null)
  const recentMenuId = useId()
  const recentSession = sessions.slice(0, 8).find(s => s.session_id === recentMenu?.sessionId)
  const menuOpen = Boolean(recentMenu && recentSession)
  const closeRecentMenu = useCallback(() => setRecentMenu(null), [])
  const escapeRecentMenu = useCallback(() => {
    closeRecentMenu()
    recentTriggerRef.current?.focus({ preventScroll: true })
  }, [closeRecentMenu])

  useClickOutside(recentMenuRef, menuOpen, closeRecentMenu, {
    target: 'window', event: 'pointerdown', capture: true,
  })
  useEscape(menuOpen, escapeRecentMenu)
  useLayoutEffect(() => {
    if (!recentMenu) return
    if (!recentSession) {
      closeRecentMenu()
      return
    }
    const node = recentMenuRef.current
    if (!node) return
    // 按实际尺寸收进视口；Portal 不受工作台 overflow/container-type 裁切。
    const { width, height } = node.getBoundingClientRect()
    const x = Math.max(8, Math.min(recentMenu.x, window.innerWidth - width - 8))
    const y = Math.max(8, Math.min(recentMenu.y, window.innerHeight - height - 8))
    if (x !== recentMenu.x || y !== recentMenu.y) {
      setRecentMenu({ ...recentMenu, x, y })
    }
  }, [recentMenu, recentSession, closeRecentMenu])
  useEffect(() => {
    if (!menuOpen) return
    const onScroll = (event: Event) => {
      if (event.target instanceof Node && recentMenuRef.current?.contains(event.target)) return
      closeRecentMenu()
    }
    window.addEventListener('blur', closeRecentMenu)
    window.addEventListener('resize', closeRecentMenu)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      window.removeEventListener('blur', closeRecentMenu)
      window.removeEventListener('resize', closeRecentMenu)
      window.removeEventListener('scroll', onScroll, true)
    }
  }, [menuOpen, closeRecentMenu])
  const builtin = {agent_id:'builtin:amo',name:'阿墨',role:'host' as const}
  const extra = agents.map(a=>({agent_id:'cli:'+a.id,name:a.name,role:'member' as const}))
  const options = [
    {title:'开发小组', hint:'点名成员处理开发任务', icon:'terminal', members:extra.filter(x=>/codex/i.test(x.agent_id)), routing:'mention'},
    {title:'研究小组', hint:'并行分析资料与文档', icon:'book', members:extra.filter(x=>/claude/i.test(x.agent_id)), routing:'parallel'},
    {title:'评审小组', hint:'邀请所有可用成员评审', icon:'users', members:extra.slice(0,7), routing:'parallel'}
  ] as const
  const custom=readTeams()
  const [removing,setRemoving]=useState<string|null>(null)
  const [notice,setNotice]=useState('')
  function removeTeam(title:string){
    try {
      localStorage.setItem(presetKey,JSON.stringify(readTeams().filter(t=>t.title!==title)))
      setRemoving(null)
      setNotice('已删除常用团队，历史群聊仍保留')
    } catch { setNotice('删除失败，请检查本地存储权限') }
  }
  return <section className="ua-team" aria-label="团队工作台">
    <div className="ut-bar"><button onClick={onExpand} aria-label="显示会话导航"><Icon name="panel"/></button><b>团队工作台</b>
      <button onClick={onManage}><Icon name="sliders"/>智能体管理</button>
      <button onClick={onToggle} aria-pressed={monitoring}><Icon name="activity"/>{monitoring?'收起监控':'资源监控'}</button></div>
    <div className="ut-content">
      <div className="ut-hero"><div><small>UNIVERSAL AGENT　 /　 协作空间</small>
        <h1>今天，和谁一起工作？</h1>选择常用团队，或自定义协作成员。</div><Robot className="ut-bot" mood="idle"/></div>
      <h2>我的团队<button onClick={()=>onNew()}><Icon name="plus"/>自定义团队</button></h2>
      <div className="ut-cards">
        {options.map(({title,hint,icon,members,routing},idx)=>{
          const ready=members.length>0
          return <button key={title} onClick={()=>ready?onNew({title,participants:[builtin,...members],routing}):onManage()}>
            <span className="ut-art"><Icon name={icon} size={36}/></span>
            <b>{title}</b><small>{hint}</small>
            <span className="member-line">{ready && [builtin,...members].map(p=><MemberIcon key={p.agent_id} id={p.agent_id}/>)}{ready?['阿墨',...members.map(x=>x.name)].join(' · '):['接入 Codex','接入 Claude Code','接入外部智能体'][idx]} →</span>
          </button>
        })}
        {custom.map(t=><div className="ut-saved" key={t.title}>
          <button onClick={()=>onNew(t)}><Icon name="users"/><b>{t.title}</b>
            <small>{t.participants?.map(p=>p.name).join(' · ')}</small><span>使用团队 →</span></button>
          <div className="ut-actions">
            {removing===t.title ? <>
              <span>只删除预设？</span>
              <button onClick={()=>setRemoving(null)}>取消</button>
              <button onClick={()=>removeTeam(t.title)}>确认删除</button>
            </> : <>
              <button onClick={()=>onNew(t,true)}><Icon name="pencil" size={14}/>编辑</button>
              <button onClick={()=>{setNotice('');setRemoving(t.title)}}><Icon name="trash" size={14}/>删除</button>
            </>}
          </div>
        </div>)}
      </div>
      {notice && <p role="status">{notice}</p>}
      <h2>最近协作</h2>
      {sessions.length===0&&<small>创建群聊后，可以在这里继续协作。</small>}
      {sessions.slice(0,8).map(s=><button
        type="button"
        className="ut-recent"
        key={s.session_id}
        aria-haspopup="menu"
        aria-expanded={menuOpen && recentMenu?.sessionId === s.session_id}
        aria-controls={menuOpen && recentMenu?.sessionId === s.session_id ? recentMenuId : undefined}
        onClick={() => {
          closeRecentMenu()
          onSelect(s.session_id)
        }}
        onContextMenu={event => {
          event.preventDefault()
          event.stopPropagation()
          recentTriggerRef.current = event.currentTarget
          const rect = event.currentTarget.getBoundingClientRect()
          const keyboard = event.clientX === 0 && event.clientY === 0
          setRecentMenu({
            sessionId: s.session_id,
            x: keyboard ? rect.left : event.clientX,
            y: keyboard ? rect.bottom : event.clientY,
          })
        }}
      >
        <Icon name="users"/>{s.title||'群聊'}<small>{s.cwd}</small><Icon name="chevronRight"/></button>)}
    </div>
    {recentMenu && recentSession && createPortal(
      <div
        ref={recentMenuRef}
        id={recentMenuId}
        className="ut-recent-menu"
        role="menu"
        aria-label={`${recentSession.title || '群聊'} 协作操作`}
        style={{ left: recentMenu.x, top: recentMenu.y }}
        onClick={event => event.stopPropagation()}
        onContextMenu={event => {
          event.preventDefault()
          event.stopPropagation()
        }}
      >
        <button
          type="button"
          className="ut-recent-menu__item"
          role="menuitem"
          autoFocus
          onClick={() => {
            closeRecentMenu()
            onSelect(recentSession.session_id)
          }}
        >
          <Icon name="chevronRight" size={14}/><span>打开协作</span>
        </button>
        <button
          type="button"
          className="ut-recent-menu__item ut-recent-menu__item--danger"
          role="menuitem"
          onClick={() => {
            closeRecentMenu()
            confirmRemove(
              recentSession.title || '群聊',
              '会话会移入 _trash 目录，可手动恢复。',
              () => onRemove(recentSession.session_id),
              { kind: '会话' },
            )
          }}
        >
          <Icon name="trash" size={14}/><span>移除协作</span>
        </button>
      </div>,
      document.body,
    )}
  </section>
}

type Sample = Awaited<ReturnType<typeof api.groupResources>> & {time:number}
type Member = Sample['members'][number]
const keys = ['cpu_percent','memory_bytes','tokens'] as const
type Metric = typeof keys[number]
const fields = {cpu_percent:'CPU',memory_bytes:'内存',tokens:'累计 Token'}
const colors=['#13987b','#627cde','#d08a37','#9876d4','#5c9bad','#cb6080']
const idOf=(m:Member)=>JSON.stringify([m.session_id,m.agent_id])
const fmt=(x:number|null|undefined,k:Metric)=>x==null?'未提供':k==='cpu_percent'?x.toFixed(1)+'%':k==='memory_bytes'?x>=1073741824?(x/1073741824).toFixed(2)+' GB':(x/1048576).toFixed(1)+' MB':x.toLocaleString()
function sum(rows:Member[],key:Metric){
  const values=rows.flatMap(m=>m[key]==null?[]:[m[key]])
  return values.length?values.reduce((a,b)=>a+b,0):null
}

function Trend({samples,metric,ids,host,mini=false}:{samples:Sample[],metric:Metric,ids:Set<string>,host:boolean,mini?:boolean}){
  const uid=useId()
  const [point,setPoint]=useState<number|null>(null)
  const values=samples.map(s=>host&&metric!=='tokens'?s.host[metric]:sum(s.members.filter(m=>ids.has(idOf(m))),metric))
  const peak=Math.max(1,...values.map(v=>v??0))
  const w=mini?100:430,h=mini?30:130
  const x=(i:number)=>4+(w-8)*i/Math.max(1,values.length-1)
  const y=(n:number)=>h-4-(h-10)*n/peak
  const n=Math.min(point??values.length-1,values.length-1)
  const path=values.map((v,j)=>v==null?'':(values[j-1]==null?'M':'L')+x(j)+' '+y(v)).join(' ')
  if(!path)return mini?null:<p className="ut-note">暂无可归属的{fields[metric]}读数</p>
  return <div className={mini?'ut-mini':'ut-chart'}>
    <svg viewBox={'0 0 '+w+' '+h} preserveAspectRatio="none"
      onPointerLeave={()=>setPoint(null)} onPointerMove={e=>{const r=e.currentTarget.getBoundingClientRect();setPoint(Math.max(0,Math.round((values.length-1)*(e.clientX-r.left)/r.width)))}}>
      <defs><linearGradient id={uid} x2="0" y2="1"><stop stopColor="currentColor" stopOpacity=".2"/><stop offset="1" stopColor="currentColor" stopOpacity="0"/></linearGradient></defs>
      {!mini&&[.1,.4,.7,1].map(r=><path key={r} d={'M0 '+r*h+'H'+w} stroke="var(--rule)" strokeDasharray="4 4"/>)}
      {!values.includes(null)&&<path fill={'url(#'+uid+')'} d={path+' L'+x(values.length-1)+' '+h+' H4Z'}/>}
      <path d={path} fill="none" stroke="currentColor" vectorEffect="non-scaling-stroke" strokeWidth="2"/>
      {values.map((v,j)=>v!=null&&(j===n||values[j-1]==null)&&<circle key={j} cx={x(j)} cy={y(v)} r="3" fill="currentColor"/>)}
    </svg>
    {!mini&&<small>{new Date(samples[n].time).toLocaleTimeString()}　{fmt(values[n],metric)}　·　峰值 {fmt(Math.max(...values.map(v=>v??0)),metric)}</small>}
  </div>
}
export function ResourcePanel({full,toggle,close,sessions}:{full:boolean,toggle:()=>void,close:()=>void,sessions:SessionMeta[]}){
  const [data,setData]=useState<Sample[]>([])
  const [paused,setPaused]=useState(false)
  const [error,setError]=useState('')
  const [workspace,filter]=useState('')
  const [selection,select]=useState('host')
  const [metric,choose]=useState<Metric>('cpu_percent')
  const [period,setPeriod]=useState(60)
  useEffect(()=>{
    if(paused)return
    const controller=new AbortController()
    let timer:number
    async function poll(){
      try {
        const result=await api.groupResources(AbortSignal.any([controller.signal,AbortSignal.timeout(10000)]))
        if(controller.signal.aborted)return
        setData(prev=>[...prev.slice(-60),{...result,time:Date.now()}])
        setError('')
      } catch(e) {
        if(!controller.signal.aborted)setError(errorText(e))
      }
      if(!controller.signal.aborted)timer=window.setTimeout(poll,2000)
    }
    void poll()
    return ()=>{controller.abort();window.clearTimeout(timer)}
  },[paused])
  const latest=data.at(-1)
  const meta=new Map(sessions.map(s=>[s.session_id,s]))
  const directory=(m:Member)=>m.worktree||meta.get(m.session_id)?.cwd||'未指定工作区'
  const name=(m:Member)=>meta.get(m.session_id)?.participants?.find(p=>p.agent_id===m.agent_id)?.name|| (m.agent_id==='builtin:amo'?'阿墨':m.agent_id.replace(/^cli:/,''))
  const reported = new Map((latest?.members??[]).map(m=>[idOf(m),m]))
  const all: Member[]=[]
  for(const s of sessions){
    for(const p of s.participants??[]){
      const key=JSON.stringify([s.session_id,p.agent_id])
      const row=reported.get(key)
      all.push(row ? {...row,worktree:row.worktree??p.worktree} : {
        session_id:s.session_id,agent_id:p.agent_id,active:false,worktree:p.worktree,
        tokens:null,memory_bytes:null,cpu_percent:null
      })
      reported.delete(key)
    }
  }
  for(const m of reported.values()) if(m.active||meta.has(m.session_id))all.push(m)
  all.sort((a,b)=>Number(b.active)-Number(a.active))
  const rows=all.filter(m=>!workspace||directory(m)===workspace)
  const selected=rows.find(m=>idOf(m)===selection)
  const scope=selected?[selected]:rows
  const ids=new Set(scope.map(idOf))
  const samples=data.filter(s=>s.time>=(latest?.time??0)-period*1000)
    .map(s=>workspace ? {...s,members:s.members.filter(m=>directory(m)===workspace)} : s)
  const host=selection==='host'&&metric!=='tokens'
  const total=sum(rows,metric)
  let offset=0
  const parts=rows.flatMap((m,index)=>{
    const val=m[metric]
    if(!total||!val)return []
    const start=offset
    const percent=100*val/total
    offset+=percent
    return [{m,percent,start,color:colors[index%colors.length]}]
  })
  const scopeName=selected?name(selected)+' · '+(meta.get(selected.session_id)?.title||selected.session_id):'已上报成员'
  const chartProps={samples,ids,metric,host}
  return <section aria-label="协作资源监控" className={'ua-res '+(full?'ut-full':'ut-side')}>
    <div className="ut-bar"><b><Icon name="activity"/>{full?'协作资源看板':'资源监控'}</b>
      <button onClick={()=>setPaused(x=>!x)}>{paused?'继续刷新':'暂停刷新'}</button>
      <button title={full?'切回侧栏':'展开全景看板'} onClick={toggle}><Icon name={full?'collapse':'expand'}/></button>
      <button title="关闭监控" onClick={close}><Icon name="x"/></button>
    </div>
    {error&&<p role="alert">读取失败，{latest?'保留上次读数':'暂无数据'}。{error}</p>}
    {!latest&&!error&&<p role="status">{paused?'已暂停':'正在读取资源…'}</p>}
    {latest&&<>
      <div className="ut-filter"><select aria-label="筛选监控工作区" value={workspace} onChange={e=>{filter(e.target.value);select('')}}>
        <option value="">全部工作区</option>{[...new Set([...all.map(directory),...(workspace?[workspace]:[])])].map(w=><option key={w}>{w}</option>)}
      </select><small>{rows.filter(m=>m.active).length} 运行中 · {new Date(latest.time).toLocaleTimeString()}</small></div>
      <button className={'ut-host '+(host?'selected':'')} onClick={()=>{select(host?'':'host');if(metric==='tokens')choose('cpu_percent')}}>
        <b>UA 服务进程</b><span>CPU {fmt(latest.host.cpu_percent,'cpu_percent')}</span><span>内存 {fmt(latest.host.memory_bytes,'memory_bytes')}</span>
      </button>
      {latest.codex_shared?.memory_bytes!=null&&<div className="ut-host"><b>Codex 共享进程</b><span>CPU {fmt(latest.codex_shared.cpu_percent,'cpu_percent')}</span><span>内存 {fmt(latest.codex_shared.memory_bytes,'memory_bytes')}</span></div>}
      <small>{host?'CPU、内存为服务进程 · Token 为筛选成员':scopeName}</small>
      <div className="ut-kpis">{keys.map((k,j)=>{
        const server=selection==='host'&&k!=='tokens'
        const v=server?latest.host[k]:sum(scope,k)
        return <button style={{color:colors[j]}} key={k} aria-pressed={metric===k} onClick={()=>{choose(k);if(k==='tokens'&&selection==='host')select('')}}>
          <small>{fields[k]}</small><b>{fmt(v,k)}</b>
          <Trend {...chartProps} host={server} metric={k} mini/>
        </button>
      })}</div>
      <div className="ut-charts">
        <div className="ut-box" style={{color:colors[keys.indexOf(metric)]}}>
          <div className="ut-filter"><b>{host?'服务进程':scopeName} · {fields[metric]}</b>
            <select value={period} aria-label="监控时间范围" onChange={e=>setPeriod(Number(e.target.value))}>{[30,60,120].map(n=><option value={n} key={n}>近 {n} 秒</option>)}</select>
          </div>
          <Trend {...chartProps}/>
          {selection&&<button className="ut-back" onClick={()=>select('')}>← 返回成员汇总</button>}
        </div>
        {full&&<div className="ut-box"><b>成员{fields[metric]}占比</b>
          {parts.length?<div className="ut-ring"><div style={{background:'conic-gradient('+parts.map(p=>p.color+' '+p.start+'% '+(p.start+p.percent)+'%').join(',')+')'}}><b>{fmt(total,metric)}</b></div>
            <div>{parts.map(({m,percent,color})=><button key={idOf(m)} onClick={()=>select(idOf(m))} title={directory(m)}><i style={{background:color}}/>{name(m)} · {meta.get(m.session_id)?.title||m.session_id}　{percent.toFixed(1)}%</button>)}</div>
          </div>:<p className="ut-note">暂无可计算占比的成员数据</p>}
        </div>}
      </div>
      <div className="ut-box ut-members"><b>智能体实例 · {rows.length}</b>
        {!rows.length&&<p>当前没有可展示的群聊实例。打开群聊并派发任务后查看。</p>}
        {rows.map(m=><button className={'ut-member '+(m===selected?'selected':'')} key={idOf(m)} onClick={()=>select(m===selected?'':idOf(m))}>
          <span><b className="member-line"><MemberIcon id={m.agent_id}/>{name(m)}</b><small>{m.active?'● 运行中':'未运行'} · {meta.get(m.session_id)?.title||m.session_id}</small></span>
          <span title={directory(m)}>{directory(m)}</span>
          {keys.map((k,j)=>{
            const value=m[k],base=sum(rows,k)
            return <span key={k}><small>{fields[k]}</small>{fmt(value,k)}<i style={{background:colors[j],width:(base&&value?value/base*100:0)+'%'}}/></span>
          })}
        </button>)}
      </div>
      <p>每 2 秒刷新，趋势从打开面板开始记录。服务进程单列，点击查看趋势。CPU 按整机核数折算，首次采样无读数。内存为进程 RSS，不含子进程。共享进程不分摊，成员只汇总独占进程或已上报用量。Token 按群聊成员累计已上报的输入和输出，不按工作目录拆分。首次打开时分批读取历史记录。</p>
    </>}
  </section>
}
