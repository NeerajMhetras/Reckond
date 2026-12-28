import { useObservation, useRecorder } from '../hooks/useObservation'
import { useEffect, useState } from 'react'
import { api } from '../services/api'
import { navigate } from '../hooks/useHashRoute'
import { SectionTitle } from '../components/common/SectionTitle'
import { EmptyState, Notice, SkeletonRow } from '../components/common/Feedback'
import { MediaRow } from '../components/media/MediaRow'

export function HomePage({ user, mediaType = '' }) {
  const [popular, setPopular] = useState([])
  const [delivery, setDelivery] = useState(null)
  const recommendations = delivery && delivery.owner === user && !mediaType ? delivery.items : []
  const proof = recommendations.length ? delivery.proof : null
  const record = useRecorder(user, proof, proof)
  const hero = useObservation(record, recommendations[0]?.id)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  useEffect(() => {
    let active = true
    Promise.all([api.media(mediaType, 24), !mediaType && user ? api.delivery() : Promise.resolve({ rows: [] })])
      .then(([media, picks]) => {
        if (!active) return
        setPopular(media.items || [])
        setDelivery({ owner: user, items: picks.rows.map(item => item.media), proof: picks.proof })
      })
      .catch(err => { if (active) setError(err.message) }).finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [user, mediaType])

  const featured = recommendations[0] || popular[0]
  return <>
    <section ref={hero} className="hero-panel" style={{ backgroundImage: featured?.backdrop_url ? `url(${featured.backdrop_url})` : featured?.poster_url ? `url(${featured.poster_url})` : undefined }}>
      <div className="hero-copy"><p className="eyebrow">YOUR ENTERTAINMENT UNIVERSE</p><h1>{featured?.title || 'Find your next favorite.'}</h1><p>{featured?.description || 'Discover films, series, books, and games that stay with you.'}</p><button className="primary" onClick={() => {
        if (featured) {
          record?.('recommendation_click', featured.id)
          navigate(`/media/${featured.id}`)
        }
      }}>Explore the pick <span>→</span></button></div><div className="hero-badge">FEATURED PICK</div>
    </section>
    <div className="page-content">{error && <Notice message={error} />}
      {!mediaType && <section className="section-block"><SectionTitle label="For you" note={user ? 'Picked from your taste' : 'Sign in to unlock your picks'} />{loading ? <SkeletonRow /> : recommendations.length ? <MediaRow record={record} items={recommendations} /> : <EmptyState message="Your personal shelf is waiting." action="Sign in to get recommendations" href="#/login" />}</section>}
      <section className="section-block"><SectionTitle label={mediaType || 'Popular now'} note={mediaType ? `Explore ${mediaType} on Reckond` : 'What the Reckond community is exploring'} />{loading ? <SkeletonRow /> : popular.length ? <MediaRow items={popular} /> : <EmptyState message={`No ${mediaType || 'media'} found yet.`} action="Explore everything" href="#/" />}</section>
    </div>
  </>
}
