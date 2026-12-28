import { MediaCard } from './MediaCard'

export function MediaRow({ items, record }) {
  return <div className="media-row">{items.map((item) => <MediaCard record={record} key={item.id || item.external_id} item={item} />)}</div>
}
