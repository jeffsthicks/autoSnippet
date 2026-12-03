import Lean

open Lean Meta

namespace FormalizationExplorer

/-- Preserve the pretty printer's association between displayed notation and
    elaborated constants, even when the constant's name is hidden by notation. -/
private partial def fragments (infos : SubExpr.PosMap Elab.Info)
    (tree : Widget.TaggedText (Nat × Nat)) (target : Json := .null) : MetaM (Array Json) := do
  match tree with
  | .text s => return #[toJson (s, target)]
  | .append ts => return (← ts.mapM (fun t => fragments infos t target)).flatten
  | .tag (pos, _) t =>
    let some (.ofTermInfo info) := infos.get? pos | fragments infos t target
    let e := info.expr
    let tag ← withLCtx' info.lctx do
      if let some n := e.getAppFn.constName? then
        return Json.mkObj [("name", toJson n.toString)]
      if let some id := e.fvarId? then
        if let some decl := info.lctx.find? id then
          return Json.mkObj [("binder", toJson decl.userName.toString),
            ("type", toJson (toString (← ppExpr decl.type)))]
      return Json.null
    fragments infos t tag

def render (e : Expr) : MetaM Json := do
  let ⟨fmt, infos⟩ ← PrettyPrinter.ppExprWithInfos e
  return toJson (← fragments infos (Widget.TaggedText.prettyTagged fmt))

private def inspectDecl (env : Environment) (n : Name) (info : ConstantInfo) :
    MetaM (Json × Array Name) := do
  let fields := if isStructure env n then (getStructureFields env n).map (fun f => n ++ f) else #[]
  let (kind, body, extra) := match info with
    | .defnInfo d => ("Definition", some d.value, #[])
    | .thmInfo _ => ("Theorem", none, #[])
    | .inductInfo i => (if isStructure env n then "Structure" else "Inductive type", none, i.ctors.toArray)
    | .ctorInfo _ => ("Constructor", none, #[])
    | .axiomInfo _ => ("Axiom", none, #[])
    | .opaqueInfo _ => ("Opaque constant", none, #[])
    | _ => ("Constant", none, #[])
  let refs := (info.type.getUsedConstants ++ (body.map Expr.getUsedConstants).getD #[] ++ fields ++ extra)
    |>.filter (fun ref => ref != n && !ref.isInternal) |>.toList.eraseDups.toArray
  let moduleName := env.getModuleIdxFor? n |>.map (fun idx => env.allImportedModuleNames[idx.toNat]!)
  return (Json.mkObj [("name", toJson n.toString), ("module", toJson (moduleName.map Name.toString)),
    ("kind", toJson kind), ("signature", ← render info.type), ("body", toJson (← body.mapM render)),
    ("components", toJson (refs.map Name.toString))], refs)

/-- Supplemental theorems identify the two declarations by the heads of a
    checked pointwise equality. They live outside the admitted project. -/
def specializations (allowed : Array String) : MetaM (Array String) := do
  let env ← getEnv
  let mut endpoints := #[]
  for (n, info) in env.constants.map₂.toList do
    unless n.getPrefix == `ExplorerSpecializations do continue
    let .thmInfo thm := info | continue
    let (source, target) ← forallTelescope thm.type fun _ conclusion => do
      let some (_, lhs, rhs) := conclusion.eq? | throwError "{n}: expected an equality"
      let some source := lhs.getAppFn.constName? | throwError "{n}: expected a declaration on the left"
      let some target := rhs.getAppFn.constName? | throwError "{n}: expected a declaration on the right"
      return (source, target)
    unless source != target && (env.getModuleIdxFor? source).isSome && (env.getModuleIdxFor? target).isSome do
      throwError "{n}: endpoints must be distinct imported declarations"
    let axioms := (← collectAxioms n).map Name.toString
    unless axioms.all allowed.contains do throwError "{n}: unexpected axioms {axioms}"
    let relation := Json.mkObj [("source", toJson source.toString), ("target", toJson target.toString),
      ("theorem", toJson n.toString), ("statement", toJson (toString (← ppExpr thm.type))),
      ("axioms", toJson axioms)]
    IO.println ("AF_SPECIALIZATION " ++ relation.compress)
    endpoints := endpoints ++ #[source.toString, target.toString]
  if endpoints.isEmpty then throwError "Expected a theorem in namespace ExplorerSpecializations"
  return endpoints

def extract (roots projectModules : Array String) : MetaM Unit := do
  let env ← getEnv
  let projects := Std.HashSet.ofList projectModules.toList
  let mut queue := roots.map (fun r => (r.toName, 0))
  let mut seen : Std.HashSet Name := {}
  let mut modules : Std.HashSet Name := {}
  let mut i := 0
  while i < queue.size && seen.size < max 1200 roots.size do
    let (n, externalDepth) := queue[i]!
    i := i + 1
    if seen.contains n then continue
    let some info := env.find? n | continue
    seen := seen.insert n
    if let some idx := env.getModuleIdxFor? n then
      let mod := env.allImportedModuleNames[idx.toNat]!
      unless modules.contains mod do
        let path ← findOLean mod
        IO.println ("AF_MODULE " ++ (toJson (mod.toString, path.toString)).compress)
        modules := modules.insert mod
    let (node, refs) ← inspectDecl env n info
    IO.println ("AF_NODE " ++ node.compress)
    for ref in refs do
      let moduleName := env.getModuleIdxFor? ref |>.map (fun idx => env.allImportedModuleNames[idx.toNat]!.toString)
      let depth := if projects.contains (moduleName.getD "") then 0 else externalDepth + 1
      if depth ≤ 2 && !seen.contains ref then queue := queue.push (ref, depth)
end FormalizationExplorer
