export type ReorderableNode = { id: string; kind: string }

export function reorderLinearNodes<T extends ReorderableNode>(
  nodes: readonly T[],
  draggedId: string,
  targetId: string,
  position: 'before' | 'after',
): readonly T[] {
  const from = nodes.findIndex((node) => node.id === draggedId)
  const target = nodes.findIndex((node) => node.id === targetId)
  if (from <= 0 || target < 0 || from === target) return nodes

  const destination = target + (position === 'after' ? 1 : 0) - (from < target ? 1 : 0)
  if (destination < 1 || destination >= nodes.length) return nodes
  if (destination === from) return nodes

  const reordered = [...nodes]
  const [moving] = reordered.splice(from, 1)
  reordered.splice(destination, 0, moving)
  return reordered
}
