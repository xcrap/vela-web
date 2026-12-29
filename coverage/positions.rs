// Test builds use the matching compiler's parser, including its byte offsets.
// No compiler files are changed. This helper emits offsets, never source text.
mod ast;
mod lexer;
mod parse;
use ast::{Block, Expr, E, S};
use std::collections::HashMap;

// For each operator keep the first token of its left operand. Parentheses
// are absent from the AST, so include any matching opens during token lookup.
fn first(expr: &Expr) -> usize {
    match &expr.node() {
        E::Binary(_, left, _) => first(left),
        E::Unary(op, left) if op == "?" => first(left),
        _ => expr.pos(),
    }
}

#[derive(Default)]
struct Positions {
    origins: HashMap<String, String>,
    statements: Vec<usize>,
    choices: Vec<(usize, usize, String)>,
}

// Keep the declaration that determines a local's result type. The checked
// symbol map supplies the actual return and parameter types to the writer.
fn origin(expr: &Expr, out: &Positions) -> String {
    match &expr.node() {
        E::Call(name, args) if *name == "success" && args.len() == 1 => {
            match args.first().unwrap().1.node() {
                E::Bool(_) => "Result<bool>".into(),
                E::Num(_) => "Result<u64>".into(),
                E::Float(_) => "Result<f64>".into(),
                E::Call(name, _) => format!("success:{name}"),
                _ => "Result".into(),
            }
        }
        E::Var(name) | E::Call(name, _) => out
            .origins
            .get(*name)
            .cloned()
            .unwrap_or_else(|| (*name).to_owned()),
        _ => "-".into(),
    }
}

fn expression(expr: &Expr, out: &mut Positions) {
    match &expr.node() {
        E::Array(items) => items.iter().for_each(|(_, item)| expression(&item, out)),
        E::Closure(callback) => block(callback.body(), out),
        E::Unary(op, value) if op == "?" => {
            out.choices
                .push((expr.pos(), first(value), origin(value, out)));
            expression(value, out);
        }
        E::Unary(_, value) | E::Index(_, value) => expression(value, out),
        E::Call(_, args) => args.iter().for_each(|(_, arg)| expression(&arg, out)),
        E::Binary(op, a, b) => {
            if matches!(op.as_str(), "&&" | "||") {
                out.choices.push((expr.pos(), first(a), "-".into()));
            }
            expression(a, out);
            expression(b, out);
        }
        E::Num(_)
        | E::Float(_)
        | E::Str(_)
        | E::Bool(_)
        | E::Var(_)
        | E::Field(_, _)
        | E::Case(_, _)
        | E::Len(_) => {}
    }
}

fn block(body: Block, out: &mut Positions) {
    let outer = out.origins.clone();
    for statement in body.iter() {
        out.statements.push(statement.pos());
        match &statement.node() {
            S::If(test, yes, no) => {
                expression(test, out);
                block(*yes, out);
                block(*no, out);
            }
            // Each arm's statements count as lines. The match itself has one
            // position, because two-way edges cannot describe its arms.
            S::Match(subject, arms) => {
                expression(subject, out);
                arms.iter().for_each(|arm| block(arm.body(), out));
            }
            S::While(test, body) => {
                expression(test, out);
                block(*body, out);
            }
            S::Range(_, from, to, body) => {
                expression(from, out);
                expression(to, out);
                block(*body, out);
            }
            S::Each(_, _, _, body) => block(*body, out),
            S::SetIndex(_, key, value) => {
                expression(key, out);
                expression(value, out);
            }
            S::Assign(name, value) => {
                expression(value, out);
                if !out.origins.contains_key(*name) {
                    out.origins.insert((*name).to_owned(), origin(value, out));
                }
            }
            S::SetField(_, _, value) | S::Eval(value) | S::Return(Some(value)) => {
                expression(value, out)
            }
            #[cfg(web_loop_control)]
            S::Break | S::Continue => {}
            S::Move(_, _) | S::Return(None) | S::ReturnMove(_) | S::Constant(_, _) => {}
        }
    }
    out.origins = outer;
}

fn main() -> Result<(), String> {
    for (file, path) in std::env::args().skip(1).enumerate() {
        let src = std::fs::read_to_string(&path).map_err(|e| e.to_string())?;
        let src: std::rc::Rc<str> = src.into();
        let mut unit = parse::unit(&src, 0).map_err(|e| format!("{path}: {}", e.message))?;
        unit.seal();
        let mut offsets = Positions::default();
        for function in unit.funcs {
            offsets.origins.clear();
            for param in &function.params {
                offsets.origins.insert(
                    param.name.clone(),
                    format!("{}:{}", function.name, param.name),
                );
            }
            block(function.body(), &mut offsets);
        }
        let tokens = lexer::lex(&src).map_err(|e| e.message)?;
        let find = |pos| {
            tokens
                .binary_search_by_key(&pos, |t| t.pos)
                .map_err(|_| "missing token")
        };
        for (pos, first, call) in offsets.choices {
            let at = find(pos)?;
            let mut start = find(first)?;
            let mut closes = 0i32;
            for token in &tokens[start..at] {
                match token.text {
                    ")" => closes += 1,
                    "(" => closes -= 1,
                    _ => {}
                }
            }
            while closes > 0 {
                if start == 0 || tokens[start - 1].text != "(" {
                    return Err("unmatched operand".into());
                }
                start -= 1;
                closes -= 1;
            }
            println!(
                "{file} {pos} {} {} {call}",
                tokens[at].text, tokens[start].pos
            );
        }
        for pos in offsets.statements {
            let at = tokens
                .binary_search_by_key(&pos, |t| t.pos)
                .map_err(|_| "missing statement")?;
            let key = tokens[at].text;
            if matches!(key, "if" | "while" | "for") {
                // A closure in the predicate can have its own block.
                let mut depth = 0;
                let end = tokens[at + 1..]
                    .iter()
                    .find(|t| {
                        match t.text {
                            "{" if depth == 0 => return true,
                            "(" | "[" | "{" => depth += 1,
                            ")" | "]" | "}" => depth -= 1,
                            _ => {}
                        }
                        false
                    })
                    .ok_or("missing conditional block")?;
                if key == "for" {
                    let mut count = 0;
                    let close = tokens[find(end.pos)?..]
                        .iter()
                        .find(|t| {
                            if t.text == "{" {
                                count += 1;
                            }
                            if t.text == "}" {
                                count -= 1;
                            }
                            count == 0
                        })
                        .ok_or("missing loop end")?;
                    println!("{file} {pos} for {} {}", end.pos, close.pos);
                } else {
                    println!("{file} {pos} {key} {} -", end.pos);
                }
            } else {
                println!("{file} {pos} stmt 0 -");
            }
        }
    }
    Ok(())
}
