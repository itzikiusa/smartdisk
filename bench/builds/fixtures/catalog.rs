use std::collections::BTreeMap;

pub fn rank(input: &str) -> Vec<(String, u64)> {
    let mut sizes = BTreeMap::new();
    for line in input.lines() {
        let (project, bytes) = line.split_once(',').expect("project,bytes");
        *sizes.entry(project.to_owned()).or_insert(0u64) += bytes.parse::<u64>().unwrap();
    }
    let mut rows = sizes.into_iter().collect::<Vec<_>>();
    rows.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    rows
}
