import { Icon } from '../../shared/Icon'

export function MemberIcon({ id }: { id: string }) {
  const kind = id === 'builtin:amo' ? 'amo' : id === 'cli:codex' ? 'codex' : id === 'cli:claude-code' ? 'claude' : 'other'
  return <span className={'member-badge badge-' + kind} aria-hidden="true">
    {kind === 'claude' ? '✳' : kind === 'amo' ? null : <Icon name={kind === 'codex' ? 'terminal' : 'users'} size={17}/>}
  </span>
}
