----------------------- MODULE HandoffctlDependencies -----------------------
\* Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
\* SPDX-License-Identifier: MIT
EXTENDS Naturals, FiniteSets, TLC

CONSTANTS Tasks, Processes, MaxRevision
ASSUME /\ Cardinality(Tasks) = 2 /\ Processes # {} /\ MaxRevision >= 2

VARIABLES edges, revision, inactive, phase, target, candidate, expected,
          previousEdges, previousRevision, outcome
vars == <<edges, revision, inactive, phase, target, candidate, expected,
          previousEdges, previousRevision, outcome>>

Acyclic(graph) ==
    /\ \A t \in Tasks : t \notin graph[t]
    /\ \A t \in Tasks : \A u \in graph[t] : t \notin graph[u]

Init ==
    /\ edges = [t \in Tasks |-> {}]
    /\ revision = [t \in Tasks |-> 1]
    /\ inactive \in [Tasks -> BOOLEAN]
    /\ phase = [p \in Processes |-> "ready"]
    /\ target \in [Processes -> Tasks]
    /\ candidate \in [Processes -> SUBSET Tasks]
    /\ expected \in [Processes -> 1..MaxRevision]
    /\ previousEdges = edges
    /\ previousRevision = revision
    /\ outcome = "none"

Attempt(p) ==
    /\ phase[p] = "ready"
    /\ LET t == target[p]
           replacement == [edges EXCEPT ![t] = candidate[p]]
           accepted == /\ inactive[t]
                       /\ expected[p] = revision[t]
                       /\ revision[t] < MaxRevision
                       /\ candidate[p] # edges[t]
                       /\ Acyclic(replacement)
       IN /\ previousEdges' = edges
          /\ previousRevision' = revision
          /\ edges' = IF accepted THEN replacement ELSE edges
          /\ revision' = IF accepted
                         THEN [revision EXCEPT ![t] = @ + 1] ELSE revision
          /\ outcome' = IF accepted THEN "accepted" ELSE "rejected"
    /\ phase' = [phase EXCEPT ![p] = "done"]
    /\ UNCHANGED <<inactive, target, candidate, expected>>

Quiescent == /\ \A p \in Processes : phase[p] = "done"
             /\ UNCHANGED vars
Next == (\E p \in Processes : Attempt(p)) \/ Quiescent
Spec == Init /\ [][Next]_vars
TypeOK == /\ edges \in [Tasks -> SUBSET Tasks]
          /\ revision \in [Tasks -> 1..MaxRevision]
          /\ phase \in [Processes -> {"ready", "done"}]
GraphValid == Acyclic(edges)
RejectedPreserves == outcome = "rejected" =>
    /\ edges = previousEdges /\ revision = previousRevision
AcceptedOneRevision == outcome = "accepted" =>
    Cardinality({t \in Tasks : revision[t] = previousRevision[t] + 1}) = 1
=============================================================================
