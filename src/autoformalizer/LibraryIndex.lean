import Lean
open Lean Meta

namespace Autoformalizer.LibraryIndex

def describe (env : Environment) (mod : String) (n : Name) (info : ConstantInfo) : MetaM Json := do
  let kind := match info with
    | .defnInfo _ => "Definition"
    | .thmInfo _ => "Theorem"
    | .inductInfo _ => if isStructure env n then "Structure" else "Inductive"
    | .ctorInfo _ => "Constructor"
    | .axiomInfo _ => "Axiom"
    | .opaqueInfo _ => "Opaque"
    | _ => "Constant"
  let fields := if isStructure env n then (getStructureFields env n).map (n ++ ·) else #[]
  let refs := (info.type.getUsedConstants ++ ((info.value? true).map Expr.getUsedConstants).getD #[] ++ fields).toList.eraseDups
  let deps := refs.filterMap fun ref => do
    let i ← env.getModuleIdxFor? ref
    return (env.allImportedModuleNames[i.toNat]!.toString, ref.toString)
  let explicitType ← withOptions (fun opts => opts.setBool `pp.explicit true) (ppExpr info.type)
  let axs ← collectAxioms n
  return Json.mkObj [
    ("name", toJson n.toString), ("kind", toJson kind), ("signature", ← FormalizationExplorer.render info.type),
    ("type", toJson (← ppExpr info.type).pretty), ("explicit", toJson explicitType.pretty),
    ("module", toJson mod), ("deps", toJson deps), ("fields", toJson (fields.map Name.toString)),
    ("axioms", toJson (axs.map Name.toString))]

/-- Read the kernel environment once per batch of changed library modules. -/
def extract (modules : Array String) : MetaM Unit := do
  let env ← getEnv
  for mod in modules do
    let some idx := env.getModuleIdx? mod.toName | throwError "Missing module {mod}"
    IO.println ("AF_MODULE " ++ (toJson mod).compress)
    for n in env.header.moduleData[idx.toNat]!.constNames do
      let some info := env.find? n | continue
      IO.println ("AF_DECL " ++ (← describe env mod n info).compress)

def one (mod name : String) : MetaM Unit := do
  let env ← getEnv
  let n := name.toName
  let some info := env.find? n | throwError "Unknown declaration {name}"
  let some i := env.getModuleIdxFor? n | throwError "Unknown origin {name}"
  unless env.allImportedModuleNames[i.toNat]!.toString == mod do throwError "Incorrect module for {name}"
  IO.println ("AF_DECL " ++ (← describe env mod n info).compress)

end Autoformalizer.LibraryIndex
