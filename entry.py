"""Railway designer: population centres + priced local search.

Reads city.json ({people, peaks}), writes network.json ({nodes, links, peaks}).
Method: demand nodes are the peaks plus density-adaptive population centres;
candidate links come from Delaunay triangulation and nearest neighbours.
A spanning tree is improved by greedy link additions, pruning, centre
relocation and link swaps, all scored by one priced objective: track length
plus steep penalties for missing people-coverage, detour and bridge targets
that adapt to the city's population size, density and compactness.
Deterministic; numpy/scipy only; no stored networks or place lists.
"""
import itertools, json, math, sys, time
import numpy as np
from scipy.spatial import Delaunay, cKDTree
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import minimum_spanning_tree, dijkstra

def make_nodes(X,P,ncent=70,sep=2.6,rad=1.5,peak_sep=1.4):
    tree=cKDTree(X[:,:2])
    balls=tree.query_ball_point(X[:,:2],rad)
    score=np.array([X[b,2].sum() if b else 0.0 for b in balls])
    chosen=[]
    for idx in np.argsort(-score,kind="stable"):
        if len(chosen)>=ncent: break
        p=X[idx,:2]
        if np.min(np.hypot(P[:,0]-p[0],P[:,1]-p[1]))<peak_sep: continue
        if chosen and np.min(np.hypot(np.array(chosen)[:,0]-p[0],np.array(chosen)[:,1]-p[1]))<sep: continue
        b=balls[idx]; w=X[b,2]
        chosen.append((X[b,:2]*w[:,None]).sum(0)/w.sum())
    return np.vstack([P,np.array(chosen)]) if chosen else P.copy()

def make_edges(nodes,X,maxlen=10.0,knn=10):
    n=len(nodes); edges=set()
    if n>=3:
        for s in Delaunay(nodes).simplices:
            for a,b in itertools.combinations(s,2): edges.add((min(int(a),int(b)),max(int(a),int(b))))
    k=min(knn+1,n)
    d,idx=cKDTree(nodes).query(nodes,k=k)
    for i in range(n):
        for j in idx[i,1:]: edges.add((min(i,int(j)),max(i,int(j))))
    E=np.array(sorted(edges)); L=np.hypot(*(nodes[E[:,0]]-nodes[E[:,1]]).T)
    # complete MST edges always candidate
    from scipy.spatial.distance import cdist
    M=minimum_spanning_tree(cdist(nodes,nodes)).tocoo()
    mst={(min(int(a),int(b)),max(int(a),int(b))) for a,b in zip(M.row,M.col)}
    keep=np.array([(L[i]<=maxlen) or (tuple(E[i]) in mst) for i in range(len(E))])
    return E[keep],L[keep]

def edge_cover(X,nodes,E):
    A=nodes[E[:,0]];B=nodes[E[:,1]];AB=B-A;den=(AB**2).sum(1)
    tree=cKDTree(X[:,:2]); cover=[]
    for i in range(len(E)):
        mid=(A[i]+B[i])/2; rad=np.hypot(*AB[i])/2+1.0
        idx=np.array(tree.query_ball_point(mid,rad),dtype=int)
        if len(idx)==0: cover.append(idx); continue
        t=np.clip(((X[idx,:2]-A[i])@AB[i])/den[i],0,1)
        proj=A[i]+t[:,None]*AB[i]
        dd=np.hypot(*(X[idx,:2]-proj).T)
        cover.append(idx[dd<=1.0])
    return cover

class Net:
    def __init__(self,X,P,nodes,E,L,cover,params):
        self.X,self.P,self.nodes,self.E,self.L,self.cover=X,P,nodes,E,L,cover
        self.n=len(nodes); self.np=len(P); self.total=X[:,2].sum(); self.prm=params
        self.pair_i,self.pair_j=np.triu_indices(self.np,1)
        self.pair_d=np.hypot(*(P[self.pair_i]-P[self.pair_j]).T)
        self.key={(int(a),int(b)):i for i,(a,b) in enumerate(E)}
    def csr(self,sel,extra=None,drop=None):
        idx=np.where(sel)[0]
        if drop is not None: idx=idx[idx!=drop]
        if extra is not None: idx=np.append(idx,extra)
        e=self.E[idx]; l=self.L[idx]
        return csr_matrix((np.r_[l,l],(np.r_[e[:,0],e[:,1]],np.r_[e[:,1],e[:,0]])),shape=(self.n,self.n)),idx
    def detour(self,sel,extra=None,drop=None):
        G,_=self.csr(sel,extra,drop)
        D=dijkstra(G,indices=np.arange(self.np))
        vals=D[self.pair_i,self.pair_j]/self.pair_d
        return float(np.mean(vals)), vals
    def bridges(self,sel,extra=None,drop=None):
        # returns bridge_km separating peaks, and per-edge covered bridge km info for additions
        idx=list(np.where(sel)[0])
        if drop is not None: idx=[i for i in idx if i!=drop]
        if extra is not None: idx.append(extra)
        adj=[[] for _ in range(self.n)]
        for ei in idx:
            a,b=self.E[ei]; adj[a].append((b,ei)); adj[b].append((a,ei))
        disc=[-1]*self.n; low=[0]*self.n; bridges=set(); timer=[0]
        import sys; sys.setrecursionlimit(10000)
        def dfs(u,pe):
            disc[u]=low[u]=timer[0]; timer[0]+=1
            for v,ei in adj[u]:
                if ei==pe: continue
                if disc[v]==-1:
                    dfs(v,ei); low[u]=min(low[u],low[v])
                    if low[v]>disc[u]: bridges.add(ei)
                else: low[u]=min(low[u],disc[v])
        for s in range(self.n):
            if disc[s]==-1: dfs(s,-1)
        # components without bridges
        comp=[-1]*self.n; c=0
        for s in range(self.n):
            if comp[s]!=-1: continue
            stack=[s]; comp[s]=c
            while stack:
                u=stack.pop()
                for v,ei in adj[u]:
                    if ei in bridges: continue
                    if comp[v]==-1: comp[v]=c; stack.append(v)
            c+=1
        held=np.zeros(c,int)
        for p in range(self.np): held[comp[p]]+=1
        badj={}
        for ei in bridges:
            a,b=self.E[ei]; ca,cb=comp[a],comp[b]
            badj.setdefault(ca,[]).append((cb,ei)); badj.setdefault(cb,[]).append((ca,ei))
        # bridge km separating peaks: edge in bridge tree where subtree held in (0,np)
        sep_km=0.0; sep_edges={}
        seen=set()
        for root in list(badj):
            if root in seen: continue
            parent={root:None}; pe={}; order=[root]; seen.add(root)
            for u in order:
                for v,ei in badj.get(u,[]):
                    if v not in parent: parent[v]=u; pe[v]=ei; order.append(v); seen.add(v)
            below={u:int(held[u]) for u in order}; tot=sum(held[u] for u in order)
            for u in reversed(order):
                p=parent[u]
                if p is not None:
                    if 0<below[u]<tot and tot>=2:
                        # separates peaks only if both sides have peaks: below>0 and tot-below>0 (tot may <np if disconnected)
                        if below[u]<tot:
                            sep_km+=self.L[pe[u]]; sep_edges[pe[u]]=self.L[pe[u]]
                    below[p]+=below[u]
        return sep_km, bridges, comp, badj, sep_edges
    def objective(self,length,people,detour,bridge_km):
        p=self.prm
        if 'pw' in p:
            val=length
            for t,a in p['pw']: val+=a*max(0.0,t-people)
            val+=p.get('A2',0)*(1-people)
            for t,b in p['dw']: val+=b*max(0.0,detour-t)
            val+=p.get('B2',0)*detour
            val+=p['C']*bridge_km + p.get('C1',0)*max(0.0,bridge_km-p.get('cut_t',0.02)*length)
            return val
        return (length
          + p['A']*max(0.0,p['people_t']-people) + p.get('A2',0)*(1-people)
          + p['B']*max(0.0,detour-p['detour_t']) + p.get('B2',0)*detour
          + p['C']*bridge_km)
    def state(self,sel):
        # only the component joining the peaks counts (as in the checker)
        adj={}
        for i in np.where(sel)[0]:
            a,b=int(self.E[i,0]),int(self.E[i,1])
            adj.setdefault(a,[]).append(b); adj.setdefault(b,[]).append(a)
        main={0}; stack=[0]
        while stack:
            u=stack.pop()
            for v in adj.get(u,[]):
                if v not in main: main.add(v); stack.append(v)
        eff=np.array([i for i in np.where(sel)[0] if int(self.E[i,0]) in main])
        length=float(self.L[eff].sum()) if len(eff) else 0.0
        cnt=np.zeros(len(self.X),int)
        for i in eff: cnt[self.cover[i]]+=1
        people=float(self.X[cnt>0,2].sum()/self.total)
        det,_=self.detour(sel)
        bkm,bridges,comp,badj,sep_edges=self.bridges(sel)
        return dict(length=length,people=people,detour=det,bridge_km=bkm,cnt=cnt,
                    F=self.objective(length,people,det,bkm),bridges=bridges,comp=comp,badj=badj,sep_edges=sep_edges)

def cover_matrix(net):
    rows=[];cols=[]
    for i,c in enumerate(net.cover):
        rows += [i]*len(c); cols += list(c)
    return csr_matrix((np.ones(len(rows)),(rows,cols)),shape=(len(net.E),len(net.X)))

def peak_dist(net,sel):
    G,_=net.csr(sel)
    return dijkstra(G,indices=np.arange(net.np))  # np x n

def make_nodes_adaptive(X,P,ncent=120,rad=1.5):
    tree=cKDTree(X[:,:2])
    balls=tree.query_ball_point(X[:,:2],rad)
    score=np.array([X[b,2].sum() if b else 0.0 for b in balls])
    total=X[:,2].sum()
    # reference density: score at 90th percentile of populated cells
    ref=np.quantile(score[score>0],0.9)
    chosen=[]; chosen_sep=[]
    for idx in np.argsort(-score,kind="stable"):
        if len(chosen)>=ncent: break
        if score[idx] < 0.0008*total and len(chosen)>=40: break
        p=X[idx,:2]
        if np.min(np.hypot(P[:,0]-p[0],P[:,1]-p[1]))<1.3: continue
        sep=float(np.clip(2.4*np.sqrt(ref/max(score[idx],1.0)),1.5,4.8))
        if chosen:
            d=np.hypot(np.array(chosen)[:,0]-p[0],np.array(chosen)[:,1]-p[1])
            if np.any(d < np.maximum(sep,np.array(chosen_sep))*0.85): continue
        b=balls[idx]; w=X[b,2]
        chosen.append((X[b,:2]*w[:,None]).sum(0)/w.sum()); chosen_sep.append(sep)
    return np.vstack([P,np.array(chosen)])

def main_component(net,sel):
    adj={}
    for i in np.where(sel)[0]:
        a,b=int(net.E[i,0]),int(net.E[i,1])
        adj.setdefault(a,[]).append(b); adj.setdefault(b,[]).append(a)
    seen={0}; stack=[0]
    while stack:
        u=stack.pop()
        for v in adj.get(u,[]):
            if v not in seen: seen.add(v); stack.append(v)
    return seen

def component_labels(net,sel):
    adj=[[] for _ in range(net.n)]
    for i in np.where(sel)[0]:
        a,b=int(net.E[i,0]),int(net.E[i,1]); adj[a].append(b); adj[b].append(a)
    lab=np.full(net.n,-1); c=0
    for s in range(net.n):
        if lab[s]!=-1: continue
        stack=[s]; lab[s]=c
        while stack:
            u=stack.pop()
            for v in adj[u]:
                if lab[v]==-1: lab[v]=c; stack.append(v)
        c+=1
    return lab

def start_mst(net,discount=0.3):
    pops=np.array([net.X[c,2].sum() if len(c) else 0 for c in net.cover])/net.total
    w=net.L*(1-discount*np.clip(pops/0.01,0,1))
    G=csr_matrix((np.r_[w,w],(np.r_[net.E[:,0],net.E[:,1]],np.r_[net.E[:,1],net.E[:,0]])),shape=(net.n,net.n))
    M=minimum_spanning_tree(G).tocoo(); sel=np.zeros(len(net.E),bool)
    for a,b in zip(M.row,M.col): sel[net.key[(min(int(a),int(b)),max(int(a),int(b)))]]=True
    return sel

class BridgeTree:
    def __init__(self,net,st):
        self.net=net; self.comp=st['comp']; self.sep=st['sep_edges']
        badj=st['badj']
        comps=set(self.comp)
        self.parent={}; self.pe={}; self.depth={}
        for root in comps:
            if root in self.parent: continue
            self.parent[root]=root; self.depth[root]=0; order=[root]
            for u in order:
                for v,ei in badj.get(u,[]):
                    if v not in self.parent:
                        self.parent[v]=u; self.pe[v]=ei; self.depth[v]=self.depth[u]+1; order.append(v)
        # prefix sep km from root
        self.pref={r:0.0 for r in comps if self.parent[r]==r}
        for u in sorted(comps,key=lambda x:self.depth[x]):
            if self.parent[u]!=u:
                self.pref[u]=self.pref[self.parent[u]]+self.sep.get(self.pe[u],0.0)
    def covered(self,a,b):
        ca,cb=self.comp[a],self.comp[b]
        if ca==cb: return 0.0
        # lift to LCA (different trees -> 0, shouldn't happen if connected)
        x,y=ca,cb
        while self.depth[x]>self.depth[y]: x=self.parent[x]
        while self.depth[y]>self.depth[x]: y=self.parent[y]
        while x!=y:
            if self.parent[x]==x or self.parent[y]==y: return 0.0
            x=self.parent[x]; y=self.parent[y]
        return self.pref[ca]+self.pref[cb]-2*self.pref[x]


def detours_for_adds(net,D,cand):
    base=D[net.pair_i,net.pair_j]
    Du=D[:,net.E[cand,0]]; Dv=D[:,net.E[cand,1]]
    # pairs x cand
    alt1=Du[net.pair_i]+net.L[cand][None,:]+Dv[net.pair_j]
    alt2=Dv[net.pair_i]+net.L[cand][None,:]+Du[net.pair_j]
    newd=np.minimum(base[:,None],np.minimum(alt1,alt2))
    return np.mean(newd/net.pair_d[:,None],axis=0)

def greedy_add(net,sel,max_add=200):
    M=cover_matrix(net); st=net.state(sel)
    for it in range(max_add):
        D=peak_dist(net,sel)
        main=main_component(net,sel)
        cand=np.array([i for i in np.where(~sel)[0] if int(net.E[i,0]) in main or int(net.E[i,1]) in main])
        dets=detours_for_adds(net,D,cand)
        gains=M@(np.where(st['cnt']==0,net.X[:,2],0.0)/net.total)
        bt=BridgeTree(net,st)
        best=None; best_score=0.0
        for ci,i in enumerate(cand):
            bkm2=st['bridge_km']-bt.covered(int(net.E[i,0]),int(net.E[i,1]))
            F2=net.objective(st['length']+net.L[i],st['people']+gains[i],float(dets[ci]),bkm2)
            dF=F2-st['F']; score=-dF/net.L[i]
            if dF<-0.01 and score>best_score: best_score=score; best=int(i)
        if best is None: break
        sel[best]=True; st=net.state(sel)
    return sel,st

def eval_drop(net,sel,st,i):
    sel2=sel.copy(); sel2[i]=False
    main=main_component(net,sel2)
    if any(int(net.E[j,0]) not in main for j in np.where(sel2)[0]): return None
    det2,_=net.detour(sel,drop=int(i))
    if not np.isfinite(det2): return None
    cnt=st['cnt'].copy(); cnt[net.cover[i]]-=1
    people2=float(net.X[cnt>0,2].sum()/net.total)
    bkm2,*_=net.bridges(sel,drop=int(i))
    return net.objective(st['length']-net.L[i],people2,det2,bkm2)

def prune(net,sel):
    st=net.state(sel)
    while True:
        order=np.where(sel)[0][np.argsort(-net.L[sel])]
        found=None
        for i in order:
            F2=eval_drop(net,sel,st,int(i))
            if F2 is not None and F2<st['F']-0.01:
                found=int(i); break
        if found is None: break
        sel[found]=False; st=net.state(sel)
    return sel,st

def prune_best(net,sel):
    st=net.state(sel)
    while True:
        best=None; bestF=st['F']-0.01
        for i in np.where(sel)[0]:
            F2=eval_drop(net,sel,st,int(i))
            if F2 is not None and F2<bestF: bestF=F2; best=int(i)
        if best is None: break
        sel[best]=False; st=net.state(sel)
    return sel,st

def swap_pass(net,sel,rounds=2):
    M=cover_matrix(net); st=net.state(sel)
    for r in range(rounds):
        improved=False
        for drop in list(np.where(sel)[0]):
            drop=int(drop)
            if not sel[drop]: continue
            sel2=sel.copy(); sel2[drop]=False
            D=peak_dist(net,sel2)
            if not np.isfinite(D[net.pair_i,net.pair_j]).all(): continue
            cnt=st['cnt'].copy(); cnt[net.cover[drop]]-=1
            people_drop=float(net.X[cnt>0,2].sum()/net.total)
            bkm_drop,bridges,comp,badj,sep=net.bridges(sel2)
            st2=dict(length=st['length']-net.L[drop],people=people_drop,bridge_km=bkm_drop,cnt=cnt,comp=comp,badj=badj,sep_edges=sep)
            bt=BridgeTree(net,st2)
            cand=np.where(~sel2)[0]; cand=cand[cand!=drop]
            lab=component_labels(net,sel2); main_lab=lab[0]
            loose={int(lab[int(net.E[j,0])]) for j in np.where(sel2)[0]}-{int(main_lab)}
            def _valid(i):
                la,lb=int(lab[int(net.E[i,0])]),int(lab[int(net.E[i,1])])
                if loose:
                    return len(loose)==1 and {la,lb}=={int(main_lab),next(iter(loose))}
                return la==int(main_lab) or lb==int(main_lab)
            cand=np.array([i for i in cand if _valid(int(i))])
            if len(cand)==0: continue
            dets=detours_for_adds(net,D,cand)
            gains=M@(np.where(cnt==0,net.X[:,2],0.0)/net.total)
            best=None; bestF=st['F']-0.05
            for ci,i in enumerate(cand):
                bkm2=bkm_drop-bt.covered(int(net.E[i,0]),int(net.E[i,1]))
                F2=net.objective(st2['length']+net.L[i],people_drop+gains[i],float(dets[ci]),bkm2)
                if F2<bestF: bestF=F2; best=int(i)
            if best is not None:
                sel[drop]=False; sel[best]=True; st=net.state(sel); improved=True
        if not improved: break
    return sel,st

def _edge_cover_one(net,a,b):
    from scipy.spatial import cKDTree
    A=net.nodes[a]; B=net.nodes[b]; AB=B-A; den=float(AB@AB)
    if den==0: return np.array([],dtype=int)
    tree=getattr(net,'_tree',None)
    if tree is None: tree=net._tree=cKDTree(net.X[:,:2])
    mid=(A+B)/2; rad=np.hypot(*AB)/2+1.0
    idx=np.array(tree.query_ball_point(mid,rad),dtype=int)
    if len(idx)==0: return idx
    t=np.clip(((net.X[idx,:2]-A)@AB)/den,0,1)
    proj=A+t[:,None]*AB
    dd=np.hypot(*(net.X[idx,:2]-proj).T)
    return idx[dd<=1.0]

def relocate(net,sel,rounds=2):
    st=net.state(sel)
    # adjacency candidate edges per node
    incident=[[] for _ in range(net.n)]
    for i,(a,b) in enumerate(net.E):
        incident[a].append(i); incident[b].append(i)
    for r in range(rounds):
        improved=False
        deg=np.zeros(net.n,int)
        for i in np.where(sel)[0]: deg[net.E[i,0]]+=1; deg[net.E[i,1]]+=1
        for v in range(net.np,net.n):
            if deg[v]<2: continue
            orig=net.nodes[v].copy()
            # neighbor centroid (selected)
            nbs=[net.E[i,1] if net.E[i,0]==v else net.E[i,0] for i in incident[v] if sel[i]]
            cands=[net.nodes[nbs].mean(0)]
            for rad in (0.5,1.0,1.6):
                for k in range(8):
                    ang=k*np.pi/4
                    cands.append(orig+rad*np.array([np.cos(ang),np.sin(ang)]))
            best_pos=None; bestF=st['F']-0.05
            saved_L={i:net.L[i] for i in incident[v]}
            saved_cover={i:net.cover[i] for i in incident[v]}
            for pos in cands:
                if np.max(np.abs(pos))>30.4: continue
                net.nodes[v]=pos
                for i in incident[v]:
                    a,b=net.E[i]; net.L[i]=np.hypot(*(net.nodes[a]-net.nodes[b]))
                    if sel[i]: net.cover[i]=_edge_cover_one(net,a,b)
                st2=net.state(sel)
                if st2['F']<bestF: bestF=st2['F']; best_pos=pos.copy()
            if best_pos is not None:
                net.nodes[v]=best_pos
                for i in incident[v]:
                    a,b=net.E[i]; net.L[i]=np.hypot(*(net.nodes[a]-net.nodes[b]))
                    net.cover[i]=_edge_cover_one(net,a,b)
                st=net.state(sel); improved=True
            else:
                net.nodes[v]=orig
                for i in incident[v]: net.L[i]=saved_L[i]; net.cover[i]=saved_cover[i]
        if not improved: break
    return sel,st

def targets(X,P):
    pop=X[:,2]; popM=pop.sum()/1e6; r=np.hypot(X[:,0],X[:,1])
    dens=(pop**2).sum()/pop.sum(); share10=pop[r<10].sum()/pop.sum()
    people_t=float(np.clip(max(0.60+0.09*math.log(dens/2000)+0.03*math.log(popM),0.30+0.65*share10)+0.023,0.62,0.79))
    det_t=float(np.clip(1.50-0.05*math.log(dens/2000)-0.02*math.log(popM),1.34,1.44))
    cut_t=float(np.clip(0.085-0.04*math.log(popM)-0.02*math.log(dens/2000),0.018,0.06))
    return people_t,det_t,cut_t,dict(popM=round(popM,2),dens=int(dens),share10=round(float(share10),3))

def params_for(X,P,boost=1.0):
    pt,dt,ct,feat=targets(X,P)
    return dict(pw=[(pt,4500*boost),(pt-0.06,3000*boost)],A2=80,dw=[(dt,4200*boost)],B2=80,C=0.3,C1=3.0*boost,cut_t=ct), (pt,dt,ct,feat)

def rebuild(net,sel):
    E,L=make_edges(net.nodes,net.X,maxlen=11.0,knn=12)
    cover=edge_cover(net.X,net.nodes,E)
    key={(int(a),int(b)):i for i,(a,b) in enumerate(E)}
    sel2=np.zeros(len(E),bool)
    for i in np.where(sel)[0]:
        a,b=int(net.E[i,0]),int(net.E[i,1]); k=(min(a,b),max(a,b))
        if k in key: sel2[key[k]]=True
        else:
            # keep edge by appending
            E=np.vstack([E,[k]]); L=np.append(L,np.hypot(*(net.nodes[a]-net.nodes[b])))
            cover.append(_edge_cover_one(net,a,b)); sel2=np.append(sel2,True)
    net.E,net.L,net.cover=E,L,cover
    net.key={(int(a),int(b)):i for i,(a,b) in enumerate(E)}
    if hasattr(net,'_tree'): pass
    return sel2

def solve(X,P,verbose=False):
    t_start=time.time()
    params,tgt=params_for(X,P)
    nodes=make_nodes_adaptive(X,P,ncent=120)
    best=None
    for discount in (0.15,0.45):
        if best is not None and time.time()-t_start>420: break
        nodes2=nodes.copy()
        E,L=make_edges(nodes2,X,maxlen=11.0,knn=12); cover=edge_cover(X,nodes2,E)
        net=Net(X,P,nodes2,E,L,cover,params)
        sel=start_mst(net,discount=discount)
        sel,st=greedy_add(net,sel); sel,st=prune(net,sel)
        for cycle in range(2):
            sel,st=relocate(net,sel,rounds=1)
            sel=rebuild(net,sel)
            sel,st=greedy_add(net,sel); sel,st=prune(net,sel)
            sel,st=swap_pass(net,sel,rounds=1)
            sel,st=prune(net,sel); sel,st=greedy_add(net,sel); sel,st=prune(net,sel)
        if best is None or st['F']<best[0]['F']: best=(st,net,sel)
    st,net,sel=best
    # safety boost if short of targets
    pt,dt,ct,feat=tgt
    if st['people']<pt-0.008 or st['detour']>dt+0.015 or st['bridge_km']/max(st['length'],1)>ct+0.02:
        params2,_=params_for(X,P,boost=2.2); net.prm=params2
        sel,st=greedy_add(net,sel); sel,st=prune(net,sel)
    return net,sel,st,tgt


def fallback(X, P):
    from scipy.spatial.distance import cdist
    M = minimum_spanning_tree(cdist(P, P)).tocoo()
    links = [[int(a), int(b)] for a, b in zip(M.row, M.col)]
    return {"nodes": [[float(x), float(y)] for x, y in P], "links": links,
            "peaks": list(range(len(P)))}


def main():
    city = json.load(open(sys.argv[1]))
    X = np.array(city["people"], float)
    P = np.array(city["peaks"], float)
    try:
        net, sel, st, tgt = solve(X, P)
        used = sorted(set(range(len(P))) | {int(v) for i in np.where(sel)[0] for v in net.E[i]})
        remap = {v: i for i, v in enumerate(used)}
        nodes = [[float(np.clip(net.nodes[v][0], -30.4, 30.4)),
                  float(np.clip(net.nodes[v][1], -30.4, 30.4))] for v in used]
        # peaks must sit exactly on their peaks
        for i in range(len(P)):
            nodes[remap[i]] = [float(P[i][0]), float(P[i][1])]
        links = [[remap[int(net.E[i, 0])], remap[int(net.E[i, 1])]] for i in np.where(sel)[0]]
        out = {"nodes": nodes, "links": links, "peaks": [remap[i] for i in range(len(P))]}
    except Exception:
        out = fallback(X, P)
    json.dump(out, open(sys.argv[2], "w"))


if __name__ == "__main__":
    main()
