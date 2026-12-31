import { createContext, useContext } from 'react'
import type { OwnerSession } from '../../core/contracts/types'
import type { TextDrafts } from '../chat/textDrafts'

export interface OwnerView {
  session: OwnerSession
  drafts: TextDrafts
  editorDrafts: Map<string, string>
  navigation: Map<'file', { path: string | null; root: string | null }>
  submittedApprovals: Set<string>
  logout: () => Promise<void>
}

export const AuthContext = createContext<OwnerView | null>(null)
export const useOwner = () => useContext(AuthContext)
