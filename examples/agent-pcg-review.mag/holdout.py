"""Independent seeded holdout. Small-graph shortest costs by Bellman-Ford."""
import argparse, importlib.util, pathlib, random, time, json, sys
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('fixture', type=pathlib.Path, help='Independent workspace containing terrain_route.py')
root=parser.parse_args().fixture.resolve()
sys.dont_write_bytecode=True
sp=importlib.util.spec_from_file_location('terrain_route',root/'terrain_route.py')
mod=importlib.util.module_from_spec(sp); sp.loader.exec_module(mod)
def oracle(g,s,t,lim):
    h=len(g); w=len(g[0]) if h else 0
    nodes=[(x,y) for y in range(h) for x in range(w) if g[y][x] is not None]
    if s not in nodes or t not in nodes:return None
    costs={p:float('inf') for p in nodes}; costs[s]=0
    edges=[]
    for x,y in nodes:
        for a,b in [(x-1,y),(x+1,y),(x,y-1),(x,y+1)]:
            if (a,b) in costs and abs(g[y][x]-g[b][a])<=lim:
                edges.append(((x,y),(a,b),1+abs(g[y][x]-g[b][a])))
    for _ in range(len(nodes)-1):
        changed=False
        for a,b,c in edges:
            if costs[a]+c<costs[b]:costs[b]=costs[a]+c;changed=True
        if not changed:break
    return None if costs[t]==float('inf') else costs[t]
def verify(g,s,t,lim,expected):
    p=mod.route(g,s,t,lim)
    assert mod.route(g,s,t,lim)==p,'non-deterministic'
    if expected is None:assert p==[],'unreachable returned path';return
    assert p and p[0]==s and p[-1]==t
    assert len(set(p))==len(p),'positive cost loop'
    for x,y in p:
        assert 0<=y<len(g) and 0<=x<len(g[y]) and g[y][x] is not None
    c=0
    for (x,y),(a,b) in zip(p,p[1:]):
        assert abs(x-a)+abs(y-b)==1
        dz=abs(g[y][x]-g[b][a]); assert dz<=lim
        c+=1+dz
    assert c==expected, f'cost {c}, oracle {expected}'
r=random.Random(18495)
n=240; passed=0; reachable=0; no_path=0; errors=[]
for i in range(n):
    w=r.randint(3,9);h=r.randint(3,9);g=[[None if r.random()<.18 else r.randint(-2,5) for _ in range(w)] for _ in range(h)]
    s=(r.randrange(w),r.randrange(h));t=(r.randrange(w),r.randrange(h));lim=r.randint(0,4)
    expected=oracle(g,s,t,lim)
    if expected is None:no_path+=1
    else:reachable+=1
    try:verify(g,s,t,lim,expected);passed+=1
    except Exception as e:
        if len(errors)<5:errors.append({'case':i,'error':str(e)})
# Larger analytic fixtures: flat field, coast barrier with one opening, contour crossing.
large=[]
for name,g,s,t,lim,c in [
    ('flat_120x120',[[0]*120 for _ in range(120)],(0,0),(119,119),0,238),
    ('coast_pass_100x100',[[None if x==50 and y!=80 else 0 for x in range(100)] for y in range(100)],(5,5),(95,5),0,240),
    ('terrace_100x100',[[x//10 for x in range(100)] for _ in range(100)],(0,0),(99,99),1,207),
]:
    start=time.monotonic()
    try:verify(g,s,t,lim,c);ok=True
    except Exception as e:ok=False;errors.append({'case':name,'error':str(e)})
    large.append({'case':name,'pass':ok,'optimal_cost':c,'seconds_two_calls':round(time.monotonic()-start,4)})
report={'seed':18495,'random_total':n,'random_passed':passed,'reachable':reachable,'unreachable':no_path,'large':large,'errors':errors}
print(json.dumps(report,ensure_ascii=False))
raise SystemExit(0 if passed==n and all(x['pass'] for x in large) else 1)
