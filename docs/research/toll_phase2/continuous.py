"""One continuous two-plaza traversal with distinct occurrence locks."""
from experiments import base, filtered, height, scan, PositionGate
from replay import Encounter


def french_pair(index, grid, results, members, cases, edges):
    small, large = 381877441177059329, 381781013964521473
    path = next(p for n,k,p in cases if k == (small,1,0)).copy()
    start = len(path)-2
    forbidden = {k for k,i,j in results}
    link, gap = base.connect(edges,path[-1],members[large][1],forbidden)
    path.extend(link[1:])
    path.append(members[large][0])
    points = [index.get_node_xy(u) for u in path]
    left = sum(index._segment_arc_length(path[i],*points[i],path[i+1],*points[i+1])[0]
               for i in range(start,len(path)-2))
    gate = PositionGate()
    locks = {small:Encounter(), large:Encounter()}
    starts = []
    index.reset_tracking()
    distance = 700+left
    while distance > -10:
        args = base.frame(index,path,distance)
        reason = gate.check(index,args,height(index,args),grid)
        hits = filtered(scan(index,args)[0],results)
        for uid, lock in locks.items():
            target = distance-left if uid == small else distance
            selected = [h for h in hits if h[0]==uid]
            valid = not reason and len(selected)==1
            measured = selected[0][3] if valid else target
            if lock.step(valid,measured,80/3.6,False):
                starts.append((uid,round(target,1)))
        distance -= 80/36
    return {"net_gap":gap, "entry_gap":round(left,2), "starts":starts}


def extra(index, grid, results, members, cases, edges):
    from collections import defaultdict
    from experiments import Comparison
    pair = french_pair(index, grid, results, members, cases, edges)
    incoming = defaultdict(list)
    for a, items in edges.items():
        for b, d, pf in items:
            incoming[b].append((a, d, pf))
    forbidden = {k for k,i,j in results}
    comp = Comparison(index, results, grid)
    rows = []
    try:
        # Fixed before examining projection results. Same three Greek sites in both environments.
        for uid in (5962819252942941451,5962819256935910615,5962819257237900505):
            for i in (0,1):
                start, end = members[uid][i], members[uid][1-i]
                path = base.prefix(incoming,start,forbidden) + [end]
                rows.extend(comp.passes(f"GR-{uid}-{i}",(uid,i,1-i),path))
    finally:
        comp.close()
    return pair,rows
