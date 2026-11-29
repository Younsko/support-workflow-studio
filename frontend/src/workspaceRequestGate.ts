export type WorkspaceRequestLease = {
  generation: number
  controller: AbortController
}

/** Cancels in-flight workspace reads and rejects responses after a session change. */
export class WorkspaceRequestGate {
  private generation = 0
  private readonly controllers = new Set<AbortController>()

  begin(): WorkspaceRequestLease {
    const controller = new AbortController()
    this.controllers.add(controller)
    return { generation: this.generation, controller }
  }

  isCurrent(lease: WorkspaceRequestLease): boolean {
    return lease.generation === this.generation && !lease.controller.signal.aborted
  }

  invalidate(): void {
    this.generation += 1
    for (const controller of this.controllers) controller.abort()
    this.controllers.clear()
  }

  finish(lease: WorkspaceRequestLease): void {
    this.controllers.delete(lease.controller)
  }
}
