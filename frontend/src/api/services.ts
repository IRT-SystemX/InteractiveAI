import type { CognitiveSnapshot } from '@/api/cognitive'
import http from '@/plugins/http'
import { useAppStore } from '@/stores/app'
import { useCardsStore } from '@/stores/cards'
import { useServicesStore } from '@/stores/services'
import type { Card } from '@/types/cards'
import type { Action, Context, Entity } from '@/types/entities'
import type { Procedure } from '@/types/procedure'
import type { Agent, FullContext, Recommendation, RecommendationJob, Trace } from '@/types/services'
import { recordTraceForSession } from '@/utils/traceSessionExport'

export type RecommendationAsk<E extends Entity = Entity> = {
  event: Card<E>['data']['metadata']
  context: Context<E>
  cognitive_snapshot?: CognitiveSnapshot
  /** Ids of the agents to ask; all of them when absent */
  agents?: Agent['id'][]
  /** Optional tuning, e.g. kpi_prediction_steps for A3S; other agents ignore it */
  options?: { kpi_prediction_steps?: number }
}

export function getRecommendation<E extends Entity = Entity>(payload: RecommendationAsk<E>) {
  return http.post<Recommendation<E>[]>('/cab_recommendation/api/v1/recommendation', payload)
}

/**
 * Starts asking for recommendations, agent by agent: the answer comes at once,
 * then `getRecommendationJob` has each agent's recommendations as it answers.
 * No request is held open while a slow agent works, which a VPN or a proxy on
 * the way can cut.
 */
export function startRecommendationJob<E extends Entity = Entity>(payload: RecommendationAsk<E>) {
  return http.post<RecommendationJob<E>>('/cab_recommendation/api/v1/recommendation/jobs', payload)
}

export function getRecommendationJob<E extends Entity = Entity>(id: RecommendationJob['id']) {
  // Silent: a failed poll is retried, the caller reports when it gives up
  return http.get<RecommendationJob<E>>(`/cab_recommendation/api/v1/recommendation/jobs/${id}`, {
    _silent: true
  })
}

/** The recommendation agents of a use case - empty when it has a single, built-in one. */
export function getAgents(useCase: Entity) {
  return http.get<Agent[]>('/cab_recommendation/api/v1/agents', { params: { use_case: useCase } })
}

export function getContext<E extends Entity = Entity>() {
  return http.get<FullContext<E>[]>(`/cabcontext/api/v1/contexts?time=${Date.now()}`)
}

export function sendTrace(payload: Trace) {
  if (payload.step === 'ASKFORHELP' && typeof payload.data === 'object' && payload.data !== null) {
    const cardId = (payload.data as { id?: unknown }).id
    if (typeof cardId === 'string') {
      const cardsStore = useCardsStore()
      const card = cardsStore._cards.find((item) => item.id === cardId)
      recordTraceForSession({
        use_case: payload.use_case,
        step: 'EVENT',
        data: {
          card_id: cardId,
          process_instance_id: card?.processInstanceId,
          start_date: card?.startDate ? new Date(card.startDate).toISOString() : undefined,
          title: card?.titleTranslated || card?.title?.parameters?.title || '',
          summary: card?.summaryTranslated || card?.summary?.parameters?.summary || '',
          metadata: card?.data.metadata
        },
        date: new Date().toISOString()
      })
    }
  }

  const tracePayload = {
    ...payload,
    date: new Date().toISOString()
  }
  recordTraceForSession(tracePayload)
  return http.post<Required<Trace>>('/cabhistoric/api/v1/traces', tracePayload)
}

export function applyRecommendation<E extends Entity = Entity>(data: Action<E>) {
  return http.post<{ message: string }>('/api/v1/recommendations', data)
}

export function getProcedure(event_type: string) {
  return http.post<Procedure>('/cab_recommendation/api/v1/procedure', {
    event: {
      event_type
    }
  })
}
export function sendFeedback<E extends Entity = Entity>(
  recommendation: Recommendation<E>,
  feedback = false
) {
  const card = useAppStore()._card!
  return http.post('/cab_capitalization/api/v1/feedbacks', {
    event_id: card.processInstanceId,
    context_id: useServicesStore().context(card.entityRecipients[0])?.id_context,
    recommandation: recommendation,
    feedback: feedback,
    feedback_date: new Date().toISOString(),
    use_case: card.entityRecipients[0]
  })
}
